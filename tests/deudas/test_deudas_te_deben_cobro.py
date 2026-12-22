"""
7.1 T2 — Cobro desde "¿Qué es esta plata?" ("Me devolvió plata que me debía") y perdonar.

Cobro: la plata que entró deja de ser ingreso y baja lo que te debe la persona; la cuenta no
cambia; si no estaba anotado lo prestado se anota y queda saldada (P1); se puede deshacer. La
plata de una deuda no se cambia desde "¿Qué es esta plata?" ni se ofrece para vincular a un
gasto. Perdonar: lo que falta pasa a gasto (o ingreso si te perdonan) sin mover plata.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import HTTPException
import pytest

from app.models.deuda import EstadoDeuda, TipoDeuda
from app.models.usuario import Moneda
from app.services import que_es_plata_service
from app.services.definiciones_service import cargar_contexto, es_gasto, es_ingreso
from app.services.deudas import errores, resumen_deudas
from app.services.deudas.altas import crear_deuda_persona, crear_prestamo
from app.services.deudas.cobros import cobrar_con_transaccion, deshacer_cobro
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import borrar_movimiento_de_deuda
from app.services.deudas.perdon import perdonar
from app.services.deudas.te_deben import prestar
from tests.deudas.ayuda_debes import banco_intereses, cuenta_libre, txs_de_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias, gasto, ingreso
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal


def _base(db, monkeypatch):
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(db)
    cuenta = cuenta_libre(db, usuario, saldo="100000")
    cats = categorias(db)
    db.commit()
    return usuario, cuenta, cats


def _totales(db, usuario):
    ctx = cargar_contexto(db, usuario.id, hoy=HOY)
    txs = txs_de_usuario(db, usuario)
    return (
        sum((D(str(t.monto)) for t in txs if es_gasto(t, ctx)), D("0")),
        sum((D(str(t.monto)) for t in txs if es_ingreso(t, ctx)), D("0")),
    )


def test_co1_cobro_con_deuda_y_deshacer(sdb, monkeypatch):
    """CO1: la plata que entró baja lo que te debe Juan y deja de ser ingreso; deshacer la vuelve."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    juan = prestar(sdb, usuario, nombre="Juan", monto="30000", billetera_id=cuenta.id, hoy=HOY)
    plata = ingreso(sdb, usuario, cuenta, cats, "10000", HOY)
    assert (cuenta.saldo_actual, _totales(sdb, usuario)) == (D("80000"), (D("0"), D("10000")))
    deuda = cobrar_con_transaccion(sdb, usuario, plata.id, deuda_id=juan.id, hoy=HOY)
    assert deuda.id == juan.id
    assert (plata.rol_deuda, plata.categoria_id, cuenta.saldo_actual) == ("cobrado", None, D("80000"))
    assert _totales(sdb, usuario) == (D("0"), D("0"))
    assert resumen_deudas(sdb, usuario.id, HOY).te_deben[0].saldo == D("20000")

    assert deshacer_cobro(sdb, usuario, plata.id, hoy=HOY) == juan.id
    assert (plata.rol_deuda, plata.movimiento_deuda_id, cuenta.saldo_actual) == (None, None, D("80000"))
    assert plata.subcategoria_id == cats["otros_ingreso"]["Cobros de personas"].id
    assert _totales(sdb, usuario) == (D("0"), D("10000"))
    assert resumen_deudas(sdb, usuario.id, HOY).te_deben[0].saldo == D("30000")
    with pytest.raises(ErrorDeuda) as e:
        deshacer_cobro(sdb, usuario, plata.id, hoy=HOY)
    assert e.value.mensaje == errores.NO_ES_COBRO


def test_co2_cobro_sin_nada_anotado_y_de_mas(sdb, monkeypatch):
    """CO2: por nombre sin nada anotado: se anota lo prestado y queda saldada; de más no frena."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    plata = ingreso(sdb, usuario, cuenta, cats, "7000", date(2026, 12, 15))
    deuda = cobrar_con_transaccion(sdb, usuario, plata.id, nombre="Leo", hoy=HOY)
    assert (deuda.estado, deuda.tipo, deuda.sentido.value) == (
        EstadoDeuda.SALDADA, TipoDeuda.PERSONA, "te_deben"
    )
    assert [m.nota for m in deuda.movimientos] == ["Lo prestado no estaba anotado", None]
    assert resumen_deudas(sdb, usuario.id, HOY).te_deben == []
    assert deshacer_cobro(sdb, usuario, plata.id, hoy=HOY) is None
    assert _totales(sdb, usuario) == (D("0"), D("7000"))

    ana = prestar(sdb, usuario, nombre="Ana", monto="5000", hoy=HOY)
    otra = ingreso(sdb, usuario, cuenta, cats, "6000", HOY)
    cobrar_con_transaccion(sdb, usuario, otra.id, nombre="ana", hoy=HOY)
    assert (ana.estado, ana.billetera_id) == (EstadoDeuda.SALDADA, cuenta.id)


def test_co3_que_es_esta_plata_y_errores(sdb, monkeypatch):
    """CO3: la plata de una deuda no se cambia en "¿Qué es esta plata?" ni se ofrece a un gasto."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    juan = prestar(sdb, usuario, nombre="Juan", monto="3000", billetera_id=cuenta.id, hoy=HOY)
    debo = crear_deuda_persona(sdb, usuario, nombre="Mi viejo", monto="100", hoy=HOY)
    plata = ingreso(sdb, usuario, cuenta, cats, "1000", HOY)
    cena = gasto(sdb, usuario, cuenta, cats, "1000", HOY)
    casos = [
        ({"deuda_id": debo.id}, errores.SOLO_TE_DEBEN),
        ({}, errores.FALTA_A_QUIEN),
    ]
    for datos, texto in casos:
        with pytest.raises(ErrorDeuda) as e:
            cobrar_con_transaccion(sdb, usuario, plata.id, hoy=HOY, **datos)
        assert e.value.mensaje == texto
    with pytest.raises(ErrorDeuda) as e:
        cobrar_con_transaccion(sdb, usuario, cena.id, nombre="Juan", hoy=HOY)
    assert e.value.mensaje == errores.SOLO_INGRESO
    dolares = prestar(sdb, usuario, nombre="Juan", monto="10", moneda=Moneda.USD, hoy=HOY)
    with pytest.raises(ErrorDeuda) as e:
        cobrar_con_transaccion(sdb, usuario, plata.id, deuda_id=dolares.id, hoy=HOY)
    assert e.value.mensaje == errores.CUENTA_MONEDA

    cobrar_con_transaccion(sdb, usuario, plata.id, deuda_id=juan.id, hoy=HOY)
    with pytest.raises(ErrorDeuda) as e:
        cobrar_con_transaccion(sdb, usuario, plata.id, deuda_id=juan.id, hoy=HOY)
    assert e.value.mensaje == errores.YA_ES_DE_DEUDA
    with pytest.raises(HTTPException) as h:
        que_es_plata_service.responder(sdb, usuario.id, plata.id, "me_pagaron", commit=False)
    assert h.value.detail == que_es_plata_service.TEXTO_PLATA_DE_DEUDA
    candidatos = que_es_plata_service.gastos_para_vincular(sdb, usuario.id, Moneda.ARS, HOY, D("1"))
    assert [c["id"] for c in candidatos] == [cena.id]


def test_co4_cobro_de_una_parte_de_gasto(sdb, monkeypatch):
    """CO4: una plata que figuraba como parte de un gasto pasa a ser una devolución."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    cena = gasto(sdb, usuario, cuenta, cats, "9000", HOY)
    plata = ingreso(sdb, usuario, cuenta, cats, "3000", HOY)
    que_es_plata_service.responder(
        sdb, usuario.id, plata.id, "parte_de_gasto", gasto_id=cena.id, commit=False
    )
    assert plata.tipo_espejo == "parte"
    juan = prestar(sdb, usuario, nombre="Juan", monto="3000", hoy=HOY)
    cobrar_con_transaccion(sdb, usuario, plata.id, deuda_id=juan.id, hoy=HOY)
    assert (plata.tipo.value, plata.reintegro_de_id, D(str(plata.monto)), plata.rol_deuda) == (
        "ingreso", None, D("3000"), "cobrado"
    )
    assert juan.estado == EstadoDeuda.SALDADA
    assert _totales(sdb, usuario) == (D("9000"), D("0"))


def test_pd1_perdonar_lo_que_te_deben(sdb, monkeypatch):
    """PD1: lo que falta pasa a gasto en Otros > Regalos sin mover la cuenta; borrar lo reabre."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    juan = prestar(sdb, usuario, nombre="Juan", monto="30000", billetera_id=cuenta.id, hoy=HOY)
    plata = ingreso(sdb, usuario, cuenta, cats, "10000", HOY)
    cobrar_con_transaccion(sdb, usuario, plata.id, deuda_id=juan.id, hoy=HOY)
    mov = perdonar(sdb, juan, hoy=HOY)
    assert (mov.monto_capital, juan.estado, cuenta.saldo_actual) == (
        D("20000"), EstadoDeuda.PERDONADA, D("80000")
    )
    perdon = next(t for t in txs_de_usuario(sdb, usuario) if t.rol_deuda == "perdon")
    assert (perdon.descripcion, perdon.subcategoria_id) == (
        "Le perdonaste a Juan lo que te debía", cats["otros_gasto"]["Regalos"].id
    )
    assert _totales(sdb, usuario) == (D("20000"), D("0"))
    assert resumen_deudas(sdb, usuario.id, HOY).te_deben == []

    borrar_movimiento_de_deuda(sdb, juan, mov.id, hoy=HOY)
    assert (juan.estado, cuenta.saldo_actual, _totales(sdb, usuario)) == (
        EstadoDeuda.ACTIVA, D("80000"), (D("0"), D("0"))
    )
    assert resumen_deudas(sdb, usuario.id, HOY).te_deben[0].saldo == D("20000")


def test_pd2_te_perdonan_y_errores(sdb, monkeypatch):
    """PD2: te perdonan (ingreso en Ayuda familiar); sin cuenta solo se anota; qué no se perdona."""
    usuario, cuenta, _cats = _base(sdb, monkeypatch)
    viejo = crear_deuda_persona(sdb, usuario, nombre="Mi viejo", monto="50000", billetera_id=cuenta.id, hoy=HOY)
    perdonar(sdb, viejo, familiar=True, hoy=HOY)
    assert (viejo.estado, cuenta.saldo_actual, _totales(sdb, usuario)) == (
        EstadoDeuda.PERDONADA, D("150000"), (D("0"), D("50000"))
    )
    sin_cuenta = prestar(sdb, usuario, nombre="Ana", monto="100", hoy=HOY)
    antes = len(txs_de_usuario(sdb, usuario))
    perdonar(sdb, sin_cuenta, hoy=HOY)
    assert (sin_cuenta.estado, len(txs_de_usuario(sdb, usuario))) == (EstadoDeuda.PERDONADA, antes)

    banco_intereses(sdb)
    prestamo = crear_prestamo(sdb, usuario, nombre="Banco", monto="1000", cuotas=2, cuota="600", hoy=HOY)
    leo = prestar(sdb, usuario, nombre="Leo", monto="100", hoy=HOY)
    casos = [
        (prestamo, {}, errores.SOLO_PERSONA_PERDON),
        (viejo, {}, errores.YA_CERRADA),
        (leo, {"fecha": date(2026, 12, 18)}, errores.FECHA_FUTURA_GENERAL),
        (leo, {"fecha": date(2026, 12, 1)}, errores.NADA_QUE_PERDONAR),
    ]
    for deuda, datos, texto in casos:
        with pytest.raises(ErrorDeuda) as e:
            perdonar(sdb, deuda, hoy=HOY, **datos)
        assert e.value.mensaje == texto
