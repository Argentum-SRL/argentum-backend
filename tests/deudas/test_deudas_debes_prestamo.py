"""
7.1 T1 — Préstamo de banco o billetera (Debés).

Escenario base (hoy 17/12/2026): Banco Nación, $ 1.000.000 en 12 cuotas recibido el 10/10 en
Galicia, tasa del BCRA 66% (estimada). La primera cuota vence al mes (10/11). Las cuotas 1 y 2 ya
salieron de la cuenta; las otras 10 esperan al job de las 00:05.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.models.deuda import EstadoDeuda, OrigenTasaDeuda, TipoMovimientoDeuda
from app.models.transaccion import TipoTransaccion
from app.models.usuario import Moneda
from app.services.definiciones_service import cargar_contexto, es_gasto, es_ingreso
from app.services.deudas import resumen_deudas
from app.services.deudas import errores
from app.services.deudas.altas import crear_prestamo
from app.services.deudas.calculo import plan_prestamo
from app.services.deudas.detalle import detalle_deuda
from app.services.deudas.edicion import borrar_deuda, editar_deuda, informar_cuota_real
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import (
    borrar_movimiento_de_deuda,
    cancelar_antes,
    marcar_no_pagada,
    registrar_pago,
)
from app.services.saldo_programado_service import aplicar_movimientos_con_fecha_llegada
from tests.deudas.ayuda_debes import banco_intereses, cantidad_txs, cuenta_libre, tasa_bcra, txs_de_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal
PLAN = plan_prestamo(D("1000000"), 12, D("66"), date(2026, 11, 10))


def _base(db, monkeypatch, **extra):
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(db)
    cuenta = cuenta_libre(db, usuario)
    banco_intereses(db)
    tasa_bcra(db, "66", HOY)
    datos = dict(nombre="Banco Nación", monto="1000000", cuotas=12, billetera_id=cuenta.id,
                 fecha=date(2026, 10, 10), hoy=HOY)
    datos.update(extra)
    deuda = crear_prestamo(db, usuario, **datos)
    db.commit()
    return usuario, cuenta, deuda


def test_p1_alta_mueve_lo_recibido_y_las_cuotas_vencidas(sdb, monkeypatch):
    """P1: entra lo recibido, salen las cuotas vencidas y las futuras quedan esperando."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    assert (deuda.tna, deuda.origen_tasa, deuda.entidad_id) == (D("66"), OrigenTasaDeuda.ESTIMADA, "nacion")
    assert deuda.fecha_primer_vencimiento == date(2026, 11, 10)
    pagos = [m for m in deuda.movimientos if m.tipo == TipoMovimientoDeuda.PAGO]
    assert [m.numero_cuota for m in pagos] == list(range(1, 13))
    assert all(m.nota == "Débito automático" for m in pagos)
    assert cantidad_txs(sdb, usuario) == 25
    esperado = D("1000000") - PLAN[0].total - PLAN[1].total
    assert cuenta.saldo_actual == esperado
    aplicadas = [tx for tx in txs_de_usuario(sdb, usuario) if tx.saldo_aplicado]
    assert len(aplicadas) == 5

    res = resumen_deudas(sdb, usuario.id, HOY)
    una = res.debes[0]
    assert (una.cuotas_pagas, una.cuotas_atrasadas, una.es_estimado) == (2, 0, True)
    assert una.saldo == D("1000000") - PLAN[0].capital - PLAN[1].capital
    assert (una.proximo.numero_cuota, una.proximo.fecha) == (3, date(2027, 1, 10))
    assert res.total_debes == {"ARS": una.saldo}


def test_p2_solo_el_costo_es_gasto_y_va_a_banco_intereses(sdb, monkeypatch):
    """P2: lo recibido no es ingreso, la devolución no es gasto, el costo sí (Banco > Intereses)."""
    usuario, _cuenta, _deuda = _base(sdb, monkeypatch)
    ctx = cargar_contexto(sdb, usuario.id, hoy=HOY)
    txs = txs_de_usuario(sdb, usuario)
    gastos = [tx for tx in txs if es_gasto(tx, ctx)]
    assert {tx.rol_deuda for tx in gastos} == {"costo"}
    assert sum(tx.monto for tx in gastos) == PLAN[0].costo + PLAN[1].costo
    assert not any(es_ingreso(tx, ctx) for tx in txs)
    costo = next(tx for tx in txs if tx.rol_deuda == "costo")
    assert costo.categoria_id is not None and costo.subcategoria_id is not None
    assert costo.descripcion == "Interés e IVA de la cuota 1 de 12 del préstamo de Banco Nación"
    pedido = next(tx for tx in txs if tx.rol_deuda == "pedido")
    assert (pedido.tipo, pedido.descripcion) == (TipoTransaccion.INGRESO, "Préstamo de Banco Nación")


def test_p3_el_job_saca_la_cuota_el_dia_que_vence(sdb, monkeypatch):
    """P3: el 10/01 el job de las 00:05 mueve la cuota 3 (P1: la cuota se registra sola)."""
    usuario, cuenta, _deuda = _base(sdb, monkeypatch)
    antes = cuenta.saldo_actual
    fijar_hoy(monkeypatch, date(2027, 1, 10))
    assert aplicar_movimientos_con_fecha_llegada(sdb) == 2
    sdb.refresh(cuenta)
    assert cuenta.saldo_actual == antes - PLAN[2].total
    assert resumen_deudas(sdb, usuario.id, date(2027, 1, 10)).debes[0].cuotas_pagas == 3


def test_p4_cuota_real_deduce_la_tasa_y_corrige_lo_que_ya_salio(sdb, monkeypatch):
    """P4: con la cuota real deja de ser estimado y las 2 cuotas que salieron se corrigen."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    informar_cuota_real(sdb, deuda, "130000", hoy=HOY)
    sdb.commit()
    assert deuda.origen_tasa == OrigenTasaDeuda.DEDUCIDA and deuda.cuota_informada == D("130000")
    nuevo = plan_prestamo(D("1000000"), 12, deuda.tna, date(2026, 11, 10))
    assert abs(nuevo[0].total - D("130000")) <= D("0.05")
    assert cuenta.saldo_actual == D("1000000") - nuevo[0].total - nuevo[1].total
    res = resumen_deudas(sdb, usuario.id, HOY).debes[0]
    assert res.es_estimado is False and res.proximo.monto == nuevo[2].total
    assert cantidad_txs(sdb, usuario) == 25
    with pytest.raises(ErrorDeuda) as e:
        informar_cuota_real(sdb, deuda, "50000000", hoy=HOY)
    assert e.value.mensaje == errores.CUOTA_IMPOSIBLE


def test_p5_cuota_no_pagada_queda_atrasada_y_se_paga_despues(sdb, monkeypatch):
    """P5: la cuota 2 no se pagó: vuelve la plata, 7 días de atraso; después se paga con recargo."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    antes = cuenta.saldo_actual
    marcar_no_pagada(sdb, deuda, 2, hoy=HOY)
    sdb.commit()
    assert cuenta.saldo_actual == antes + PLAN[1].total
    res = resumen_deudas(sdb, usuario.id, HOY).debes[0]
    assert (res.cuotas_atrasadas, res.dias_atraso, res.situacion_bcra) == (1, 7, 1)
    estados = {c.numero: c.estado for c in detalle_deuda(sdb, usuario.id, deuda.id, HOY).cuotas}
    assert (estados[1], estados[2], estados[3]) == ("paga", "atrasada", "programada")
    for numero, texto in ((5, errores.CUOTA_NO_VENCIO), (2, errores.CUOTA_NO_PAGA), (99, errores.CUOTA_NO_EXISTE)):
        with pytest.raises(ErrorDeuda) as e:
            marcar_no_pagada(sdb, deuda, numero, hoy=HOY)
        assert e.value.mensaje == texto

    mov = registrar_pago(sdb, deuda, monto=PLAN[1].total + D("5000"), hoy=HOY)
    sdb.commit()
    assert (mov.numero_cuota, mov.monto_capital, mov.monto_costo) == (2, PLAN[1].capital, PLAN[1].costo + D("5000"))
    assert cuenta.saldo_actual == antes - D("5000")
    assert resumen_deudas(sdb, usuario.id, HOY).debes[0].cuotas_atrasadas == 0
    with pytest.raises(ErrorDeuda) as e:
        registrar_pago(sdb, deuda, numero_cuota=2, hoy=HOY)
    assert e.value.mensaje == errores.CUOTA_YA_PAGA


def test_p6_cancelar_antes_y_deshacer(sdb, monkeypatch):
    """P6: cancelar paga lo que falta y no salen más cuotas; borrar la cancelación lo vuelve atrás."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    antes = cuenta.saldo_actual
    falta = D("1000000") - PLAN[0].capital - PLAN[1].capital
    mov = cancelar_antes(sdb, deuda, hoy=HOY)
    sdb.commit()
    assert (mov.monto_capital, mov.monto_costo, deuda.estado) == (falta, D("0"), EstadoDeuda.SALDADA)
    assert cuenta.saldo_actual == antes - falta
    assert len(deuda.movimientos) == 4
    assert resumen_deudas(sdb, usuario.id, HOY).debes == []
    with pytest.raises(ErrorDeuda) as e:
        registrar_pago(sdb, deuda, hoy=HOY)
    assert e.value.mensaje == errores.YA_CERRADA

    borrar_movimiento_de_deuda(sdb, deuda, mov.id, hoy=HOY)
    sdb.commit()
    assert deuda.estado == EstadoDeuda.ACTIVA and len(deuda.movimientos) == 13
    assert cuenta.saldo_actual == antes
    assert cantidad_txs(sdb, usuario) == 25


def test_p7_cancelar_con_monto_mayor_es_costo(sdb, monkeypatch):
    """P7: si para cancelar pagó más de lo que faltaba, la diferencia es costo (gasto)."""
    _usuario, _cuenta, deuda = _base(sdb, monkeypatch)
    falta = D("1000000") - PLAN[0].capital - PLAN[1].capital
    mov = cancelar_antes(sdb, deuda, monto=falta + D("12000"), hoy=HOY)
    assert (mov.monto_capital, mov.monto_costo) == (falta, D("12000"))


def test_p8_sin_cuenta_y_sin_dato_del_bcra(sdb, monkeypatch):
    """P8: sin cuenta no mueve saldo; en dólares o sin dato del BCRA queda sin tasa (estimado)."""
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(sdb)
    deuda = crear_prestamo(sdb, usuario, nombre="Mercado Pago", monto="300000", cuotas=6, hoy=HOY)
    assert (deuda.tna, deuda.entidad_id, deuda.fecha_inicio) == (None, "mercadopago", HOY)
    assert len(deuda.movimientos) == 7 and cantidad_txs(sdb, usuario) == 0
    usd = crear_prestamo(sdb, usuario, nombre="Tío", monto="1000", cuotas=10, moneda=Moneda.USD, hoy=HOY)
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert res.total_debes == {"ARS": D("300000"), "USD": D("1000")}
    assert all(d.es_estimado for d in res.debes)
    assert usd.tna is None


def test_p9_cuota_conocida_y_validaciones(sdb, monkeypatch):
    """P9: con la cuota real la tasa sale de ahí; datos que no cierran frenan con su texto."""
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(sdb)
    otro = crear_usuario(sdb, "otro@argentum.com")
    ajena = cuenta_libre(sdb, otro)
    dolares = cuenta_libre(sdb, usuario, "Dólares", Moneda.USD)
    inversion = cuenta_libre(sdb, usuario, "Balanz", es_inversion=True)
    sin_costo = crear_prestamo(sdb, usuario, nombre="Naranja X", monto="120000", cuotas=3, cuota="40000", hoy=HOY)
    assert (sin_costo.tna, sin_costo.origen_tasa) == (D("0"), OrigenTasaDeuda.SIN_COSTO)
    casos = [
        (dict(monto="0"), errores.MONTO_CERO),
        (dict(cuotas=0), errores.CUOTAS_FUERA),
        (dict(cuotas=121), errores.CUOTAS_FUERA),
        (dict(nombre="  "), errores.FALTA_NOMBRE),
        (dict(fecha=date(2026, 12, 18)), errores.FECHA_FUTURA),
        (dict(fecha_primer_vencimiento=date(2026, 12, 1)), errores.PRIMERA_CUOTA_ANTES),
        (dict(fecha_primer_vencimiento=date(2027, 12, 18)), errores.PRIMERA_CUOTA_LEJOS),
        (dict(billetera_id=ajena.id), errores.NO_EXISTE_CUENTA),
        (dict(billetera_id=dolares.id), errores.CUENTA_MONEDA),
        (dict(billetera_id=inversion.id), errores.CUENTA_INVERSION),
        (dict(cuota="50000"), errores.CUOTA_IMPOSIBLE),
    ]
    for extra, texto in casos:
        datos = dict(nombre="Banco", monto="1000", cuotas=2, fecha=date(2026, 12, 2), hoy=HOY)
        datos.update(extra)
        with pytest.raises(ErrorDeuda) as e:
            crear_prestamo(sdb, usuario, **datos)
        assert e.value.mensaje == texto


def test_p10_cambiar_cuenta_y_borrar(sdb, monkeypatch):
    """P10: las cuotas que faltan pasan a otra cuenta; borrar el préstamo devuelve todo."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    nueva = cuenta_libre(sdb, usuario, "Mercado Pago")
    editar_deuda(sdb, deuda, {"billetera_id": nueva.id, "nombre": "Nación"}, hoy=HOY)
    sdb.commit()
    txs = txs_de_usuario(sdb, usuario)
    futuras = [tx for tx in txs if tx.fecha > HOY]
    assert len(futuras) == 20 and all(tx.billetera_id == nueva.id for tx in futuras)
    assert all(tx.billetera_id == cuenta.id for tx in txs if tx.fecha <= HOY)
    assert all("Banco Nación" not in tx.descripcion for tx in txs)
    assert nueva.saldo_actual == D("0")
    borrar_deuda(sdb, deuda)
    sdb.commit()
    assert (cuenta.saldo_actual, cantidad_txs(sdb, usuario)) == (D("0"), 0)
    assert resumen_deudas(sdb, usuario.id, HOY).debes == []
