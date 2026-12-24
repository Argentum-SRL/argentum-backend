# -*- coding: utf-8 -*-
"""
Cancelar una compra en cuotas no mueve plata (lo avisa la web): el reintegro que ya entró a una cuenta
queda como ingreso; el que no movió ninguna cuenta se va con la compra. Borrar la compra sí lo devuelve.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.notificacion import NivelNotificacion, Notificacion, TipoNotificacion
from app.models.transaccion import MetodoPago, OrigenTransaccion, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import cuotas_service, reintegro_service, transaccion_service
from tests.reloj import fijar_hoy
from tests.test_tarjeta_un_pago_correcciones import (  # noqa: F401  (fixtures compartidas)
    ANIO,
    LEJOS,
    _filas,
    _sqlite_compat,
    comprar,
    db,
    e,
    entorno,
    total,
)

HOY = date(2026, 12, 6)


@pytest.fixture(autouse=True)
def _hoy(monkeypatch):
    fijar_hoy(monkeypatch, HOY)


def _en_cuotas(db, e, usd=False):
    cuenta = e["usd"] if usd else e["billetera"]
    c = transaccion_service.crear_transaccion(db, e["usuario"].id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(300), moneda=Moneda.USD if usd else Moneda.ARS, fecha=date(2026, 12, 5),
        descripcion="Celu", categoria_id=e["otros"].id, metodo_pago=MetodoPago.DEBITO, billetera_id=cuenta.id,
        es_padre_cuotas=True, info_cuotas=InfoCuotas(cantidad_cuotas=3, monto_total=D(300))))
    db.commit()
    return c, cuenta


def _reintegro(db, e, c, monto="50", fecha=HOY, recibido=True):
    reintegro_service.registrar_o_actualizar_reintegro(db, e["usuario"].id, c.id, D(monto), recibido, fecha)


def _cancelar(db, e, c):
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, e["usuario"].id)
    db.expire_all()


def _ingresos(db):
    return list(db.scalars(select(Transaccion).where(Transaccion.tipo == TipoTransaccion.INGRESO)))


@pytest.mark.parametrize("usd", [False, True])
def test_sin_tarjeta_el_reintegro_cobrado_queda_como_ingreso(db, e, usd):
    c, cuenta = _en_cuotas(db, e, usd)
    inicial = cuenta.saldo_actual
    _reintegro(db, e, c)
    _cancelar(db, e, c)
    assert cuenta.saldo_actual == inicial + 50
    [ing] = _ingresos(db)
    assert (ing.monto, ing.moneda, ing.billetera_id, ing.fecha) == (D(50), cuenta.moneda, cuenta.id, HOY)
    assert (ing.reintegro_de_id, ing.tipo_espejo, ing.descripcion) == (None, None, "Reintegro: Celu")
    assert [f.monto for f in _filas(db, e, HOY)] == [D(50)]
    assert total(db, e, *ANIO, hoy=LEJOS) == 0
    # Quedó como cualquier ingreso: borrarlo devuelve la plata una sola vez
    transaccion_service.eliminar_transaccion(db, e["usuario"].id, ing.id)
    db.expire_all()
    assert cuenta.saldo_actual == inicial


def test_borrar_la_compra_sigue_devolviendo_el_reintegro(db, e):
    c, cuenta = _en_cuotas(db, e)
    inicial = cuenta.saldo_actual
    _reintegro(db, e, c)
    transaccion_service.eliminar_transaccion(db, e["usuario"].id, c.id)
    db.expire_all()
    assert cuenta.saldo_actual == inicial
    assert _filas(db, e, HOY) == []


@pytest.mark.parametrize("recibido,fecha", [(False, None), (True, HOY + timedelta(days=20))])
def test_reintegro_que_no_llego_se_va_sin_mover_plata(db, e, recibido, fecha):
    c, cuenta = _en_cuotas(db, e)
    inicial = cuenta.saldo_actual
    _reintegro(db, e, c, fecha=fecha, recibido=recibido)
    db.add(Notificacion(
        id=uuid4(), usuario_id=e["usuario"].id, tipo=TipoNotificacion.REINTEGRO_PENDIENTE,
        nivel=NivelNotificacion.FINANCIERA_INFORMATIVA, mensaje="Falta el reintegro",
        grupo_agrupacion=f"REINTEGRO_PENDIENTE_{c.id}"))
    db.commit()
    _cancelar(db, e, c)
    assert (cuenta.saldo_actual, c.reintegro_esperado, _ingresos(db)) == (inicial, None, [])
    assert _filas(db, e, HOY) == []
    assert db.scalars(select(Notificacion)).one().archivada


@pytest.mark.parametrize("usd", [False, True])
@pytest.mark.parametrize("cuotas", [1, 3])
def test_con_tarjeta_el_reintegro_del_resumen_se_va(db, e, cuotas, usd):
    c = comprar(db, e, date(2026, 12, 5), "300", cuotas=cuotas, usd=usd)
    cuenta = e["usd"] if usd else e["billetera"]
    inicial = cuenta.saldo_actual
    _reintegro(db, e, c)
    _cancelar(db, e, c)
    assert (cuenta.saldo_actual, _ingresos(db), _filas(db, e, HOY)) == (inicial, [], [])


def test_con_tarjeta_pero_el_reintegro_entro_a_la_cuenta(db, e):
    c, cuenta = comprar(db, e, date(2026, 12, 5), "300"), e["billetera"]
    cuenta.saldo_actual += 50
    db.add(Transaccion(
        id=uuid4(), usuario_id=e["usuario"].id, tipo=TipoTransaccion.EGRESO, monto=D(-50), moneda=Moneda.ARS, fecha=HOY,
        descripcion="Reintegro: Coto", categoria_id=e["otros"].id, metodo_pago=MetodoPago.TRANSFERENCIA,
        billetera_id=cuenta.id, reintegro_de_id=c.id, tipo_espejo="reintegro", es_cuota_hija=False,
        es_padre_cuotas=False, origen=OrigenTransaccion.MANUAL))
    db.commit()
    con_reintegro = cuenta.saldo_actual
    _cancelar(db, e, c)
    assert cuenta.saldo_actual == con_reintegro
    assert [i.monto for i in _ingresos(db)] == [D(50)]


def test_el_reintegro_y_la_parte_de_otro_quedan_los_dos(db, e):
    c, cuenta = _en_cuotas(db, e)
    _reintegro(db, e, c)
    cuenta.saldo_actual += 100
    db.add(Transaccion(
        id=uuid4(), usuario_id=e["usuario"].id, tipo=TipoTransaccion.EGRESO, monto=D(-100), moneda=Moneda.ARS, fecha=HOY,
        descripcion="Juan", categoria_id=e["otros"].id, metodo_pago=MetodoPago.TRANSFERENCIA, billetera_id=cuenta.id,
        reintegro_de_id=c.id, tipo_espejo="parte", es_cuota_hija=False, es_padre_cuotas=False,
        origen=OrigenTransaccion.MANUAL))
    db.commit()
    antes = cuenta.saldo_actual
    _cancelar(db, e, c)
    assert cuenta.saldo_actual == antes
    assert sorted(i.monto for i in _ingresos(db)) == [D(50), D(100)]
