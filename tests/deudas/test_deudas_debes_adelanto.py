"""
7.1 T1 — Adelanto de sueldo (Debés): entra a la cuenta sueldo y se descuenta entero, con su
interés estimado (simple por los días + IVA), el próximo día de cobro.

Hoy 17/12/2026, tasa del BCRA 66%. Sin mes propio, el cobro es el 1/01 (empieza el mes).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.models.deuda import EstadoDeuda
from app.models.usuario import CicloTipo
from app.services.deudas import errores, resumen_deudas
from app.services.deudas.altas import crear_adelanto
from app.services.deudas.calculo import plan_adelanto
from app.services.deudas.edicion import editar_deuda
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import cancelar_antes
from app.services.saldo_programado_service import aplicar_movimientos_con_fecha_llegada
from tests.deudas.ayuda_debes import banco_intereses, cuenta_libre, tasa_bcra, txs_de_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal


def _base(db, monkeypatch, **extra):
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(db)
    cuenta = cuenta_libre(db, usuario, "Cuenta sueldo")
    banco_intereses(db)
    tasa_bcra(db, "66", HOY)
    datos = dict(nombre="Banco Provincia", monto="300000", billetera_id=cuenta.id, hoy=HOY)
    datos.update(extra)
    deuda = crear_adelanto(db, usuario, **datos)
    db.commit()
    return usuario, cuenta, deuda


def test_a1_se_descuenta_solo_el_dia_de_cobro(sdb, monkeypatch):
    """A1: entra hoy, sale entero con su costo el 1/01 (job de las 00:05)."""
    usuario, cuenta, deuda = _base(sdb, monkeypatch)
    plan = plan_adelanto(D("300000"), D("66"), HOY, date(2027, 1, 1))
    assert (deuda.fecha_primer_vencimiento, deuda.cantidad_cuotas, deuda.entidad_id) == (
        date(2027, 1, 1), 1, "provincia"
    )
    assert plan[0].interes == D("8136.99") and plan[0].costo == D("9845.76")
    assert cuenta.saldo_actual == D("300000")
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert (res.debes[0].proximo.fecha, res.debes[0].proximo.monto) == (date(2027, 1, 1), plan[0].total)
    assert res.debes[0].situacion_bcra == 1 and res.debes[0].es_estimado is True
    fijar_hoy(monkeypatch, date(2027, 1, 1))
    aplicar_movimientos_con_fecha_llegada(sdb)
    sdb.refresh(cuenta)
    assert cuenta.saldo_actual == -plan[0].costo
    assert resumen_deudas(sdb, usuario.id, date(2027, 1, 1)).debes == []
    textos = {tx.descripcion for tx in txs_de_usuario(sdb, usuario)}
    assert textos == {
        "Adelanto de sueldo de Banco Provincia",
        "Devolución del adelanto de sueldo de Banco Provincia",
        "Interés e IVA del adelanto de sueldo de Banco Provincia",
    }


def test_a2_cambiar_la_fecha_de_cobro(sdb, monkeypatch):
    """A2: si cobra otro día, el descuento se mueve; ya descontado, no se cambia."""
    _usuario, _cuenta, deuda = _base(sdb, monkeypatch, fecha_cobro=date(2026, 12, 30))
    editar_deuda(sdb, deuda, {"fecha_cobro": date(2027, 1, 5)}, hoy=HOY)
    pago = next(m for m in deuda.movimientos if m.numero_cuota == 1)
    plan = plan_adelanto(D("300000"), D("66"), HOY, date(2027, 1, 5))
    assert (pago.fecha, pago.monto_costo) == (date(2027, 1, 5), plan[0].costo)
    for fecha, texto in ((HOY, errores.COBRO_ANTES), (date(2027, 4, 1), errores.COBRO_LEJOS)):
        with pytest.raises(ErrorDeuda) as e:
            editar_deuda(sdb, deuda, {"fecha_cobro": fecha}, hoy=HOY)
        assert e.value.mensaje == texto
    with pytest.raises(ErrorDeuda) as e:
        editar_deuda(sdb, deuda, {"fecha_cobro": date(2027, 1, 10)}, hoy=date(2027, 1, 6))
    assert e.value.mensaje == errores.ADELANTO_YA_COBRADO


def test_a3_mes_propio_y_cancelar(sdb, monkeypatch):
    """A3: con mes que empieza el día 5, cobra el 5/01; cancelar antes lo cierra sin costo."""
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(sdb)
    usuario.ciclo_tipo, usuario.ciclo_valor = CicloTipo.DIA_FIJO, "5"
    cuenta = cuenta_libre(sdb, usuario)
    deuda = crear_adelanto(sdb, usuario, nombre="Galicia", monto="100000", billetera_id=cuenta.id, hoy=HOY)
    assert deuda.fecha_primer_vencimiento == date(2027, 1, 5) and deuda.tna is None
    cancelar_antes(sdb, deuda, hoy=HOY)
    assert (deuda.estado, cuenta.saldo_actual) == (EstadoDeuda.SALDADA, D("0"))
    with pytest.raises(ErrorDeuda) as e:
        crear_adelanto(sdb, usuario, nombre="Galicia", monto="1", fecha_cobro=HOY, hoy=HOY)
    assert e.value.mensaje == errores.COBRO_ANTES
