"""
7.1 T1 — Deuda con una persona (Debés): sin interés, devoluciones parciales, un solo saldo por
persona y moneda, saldo negativo sin bloquear (P1), fecha para devolver y atraso.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.models.deuda import EstadoDeuda
from app.models.usuario import Moneda
from app.services.definiciones_service import cargar_contexto, es_gasto, es_ingreso
from app.services.deudas import errores, resumen_deudas
from app.services.deudas.altas import crear_deuda_persona
from app.services.deudas.edicion import editar_deuda, informar_cuota_real
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import borrar_movimiento_de_deuda, cancelar_antes, registrar_pago
from tests.deudas.ayuda_debes import cuenta_libre, txs_de_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal


def _base(db, monkeypatch):
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(db)
    cuenta = cuenta_libre(db, usuario, saldo="10000")
    deuda = crear_deuda_persona(
        db, usuario, nombre="Mi viejo", monto="200000", billetera_id=cuenta.id,
        fecha=date(2026, 12, 1), fecha_acordada=date(2026, 12, 15), hoy=HOY,
    )
    db.commit()
    return usuario, cuenta, deuda


def test_pe1_alta_crece_la_misma_deuda_y_no_es_ingreso(sdb, monkeypatch):
    """PE1: lo prestado entra a la cuenta sin ser ingreso; otra vez la misma persona suma ahí."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    assert (deuda.clave_persona, cuenta.saldo_actual) == ("mi viejo", D("210000"))
    otra = crear_deuda_persona(sdb, usuario, nombre=" MI  VIEJO ", monto="50000", hoy=HOY)
    assert otra.id == deuda.id and deuda.nombre == "Mi viejo"
    en_dolares = crear_deuda_persona(sdb, usuario, nombre="Mi viejo", monto="300", moneda=Moneda.USD, hoy=HOY)
    assert en_dolares.id != deuda.id
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert res.total_debes == {"ARS": D("250000"), "USD": D("300")}
    viejo = next(d for d in res.debes if d.moneda == "ARS")
    assert (viejo.proximo.fecha, viejo.dias_atraso, viejo.situacion_bcra) == (date(2026, 12, 15), 2, None)
    ctx = cargar_contexto(sdb, usuario.id, hoy=HOY)
    assert not any(es_ingreso(tx, ctx) or es_gasto(tx, ctx) for tx in txs_de_usuario(sdb, usuario))


def test_pe2_devoluciones_parciales_y_de_mas(sdb, monkeypatch):
    """PE2: devuelve de a partes; si devuelve de más queda saldada sin frenar (P1)."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    registrar_pago(sdb, deuda, monto="80000", hoy=HOY)
    assert cuenta.saldo_actual == D("130000")
    assert resumen_deudas(sdb, usuario.id, HOY).debes[0].saldo == D("120000")
    tx = next(t for t in txs_de_usuario(sdb, usuario) if t.rol_deuda == "devuelto")
    assert tx.descripcion == "Le devolviste a Mi viejo"
    efectivo = cuenta_libre(sdb, usuario, "Efectivo", es_efectivo=True)
    mov = registrar_pago(sdb, deuda, monto="150000", billetera_id=efectivo.id, hoy=HOY)
    sdb.commit()
    assert efectivo.saldo_actual == D("-150000")
    assert (deuda.estado, deuda.fecha_cierre) == (EstadoDeuda.SALDADA, HOY)
    assert resumen_deudas(sdb, usuario.id, HOY).debes == []

    nueva = crear_deuda_persona(sdb, usuario, nombre="Mi viejo", monto="1000", hoy=HOY)
    assert nueva.id != deuda.id
    borrar_movimiento_de_deuda(sdb, deuda, mov.id, hoy=HOY)
    assert deuda.estado == EstadoDeuda.SALDADA
    assert efectivo.saldo_actual == D("0")


def test_pe3_borrar_y_cancelar(sdb, monkeypatch):
    """PE3: borrar una devolución la vuelve a abrir; el alta única no se borra; cancelar paga todo."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    mov = registrar_pago(sdb, deuda, monto="200000", hoy=HOY)
    assert deuda.estado == EstadoDeuda.SALDADA
    borrar_movimiento_de_deuda(sdb, deuda, mov.id, hoy=HOY)
    assert (deuda.estado, deuda.fecha_cierre, cuenta.saldo_actual) == (EstadoDeuda.ACTIVA, None, D("210000"))
    alta = deuda.movimientos[0]
    with pytest.raises(ErrorDeuda) as e:
        borrar_movimiento_de_deuda(sdb, deuda, alta.id, hoy=HOY)
    assert e.value.mensaje == errores.UNICA_ALTA
    cancelar_antes(sdb, deuda, hoy=HOY)
    assert (deuda.estado, cuenta.saldo_actual) == (EstadoDeuda.SALDADA, D("10000"))


def test_pe4_editar(sdb, monkeypatch):
    """PE4: nombre (también en sus movimientos), fecha para devolver y lo que no corresponde."""
    usuario, _cuenta, deuda = _base(sdb, monkeypatch)
    crear_deuda_persona(sdb, usuario, nombre="Juan", monto="1000", hoy=HOY)
    editar_deuda(sdb, deuda, {"nombre": "Papá", "fecha_acordada": None}, hoy=HOY)
    assert (deuda.nombre, deuda.clave_persona, deuda.fecha_acordada) == ("Papá", "papa", None)
    assert txs_de_usuario(sdb, usuario)[0].descripcion == "Te prestó Papá"
    assert resumen_deudas(sdb, usuario.id, HOY).debes[0].proximo is None
    casos = [
        ({"nombre": "juan"}, errores.OTRA_CON_ESE_NOMBRE),
        ({"fecha_acordada": date(2026, 11, 1)}, errores.ACORDADA_ANTES),
        ({"fecha_cobro": date(2027, 1, 1)}, errores.SOLO_ADELANTO),
        ({"nombre": ""}, errores.FALTA_NOMBRE),
        ({"nota": "x" * 301}, errores.NOTA_LARGA),
    ]
    for cambios, texto in casos:
        with pytest.raises(ErrorDeuda) as e:
            editar_deuda(sdb, deuda, cambios, hoy=HOY)
        assert e.value.mensaje == texto
    with pytest.raises(ErrorDeuda) as e:
        informar_cuota_real(sdb, deuda, "1000", hoy=HOY)
    assert e.value.mensaje == errores.SOLO_PRESTAMO
    with pytest.raises(ErrorDeuda) as e:
        crear_deuda_persona(sdb, usuario, nombre="Ana", monto="10", fecha=date(2026, 12, 10),
                            fecha_acordada=date(2026, 12, 9), hoy=HOY)
    assert e.value.mensaje == errores.ACORDADA_ANTES
