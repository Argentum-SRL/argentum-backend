# -*- coding: utf-8 -*-
"""
8.22 b y f (28/12/2026): una compra con tarjeta nunca cuenta antes de haberse comprado, aunque el pago
del resumen tenga una fecha anterior; y la descripción del pago nombra bien a la tarjeta.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import TransaccionUpdate
from app.services import pago_resumen_service, reintegro_service, transaccion_service
from tests.reloj import fijar_hoy
from tests.test_tarjeta_un_pago_modulos import _sqlite_compat, comprar, db, e, entorno, hijas  # noqa: F401

# La Visa cierra el 28 y vence el 10: del 29/10 al 28/11 entra en el resumen del 10/12
PRIMERA, TARDIA, VENCE = date(2026, 11, 3), date(2026, 11, 25), date(2026, 12, 10)
PAGO_ATRASADO = date(2026, 11, 15)


@pytest.fixture(autouse=True)
def _reloj(monkeypatch):
    fijar_hoy(monkeypatch, VENCE)


def _pagar(db, e, dia, monto=None, **kw):
    return pago_resumen_service.pagar_resumen_tarjeta(
        db, e["usuario"].id, e["tarjeta"].id, fecha_pago=dia, billetera_id=e["billetera"].id,
        fecha_resumen=VENCE, monto=None if monto is None else D(monto), **kw)


def _pago(db) -> Transaccion:
    return db.execute(select(Transaccion).where(Transaccion.pago_resumen_vencimiento.is_not(None))).scalars().first()


def _cuando(db, *compras) -> list[date]:
    db.expire_all()
    return [hijas(db, c)[0].fecha for c in compras]


@pytest.mark.parametrize("cuotas", [1, 3])
def test_pagar_con_fecha_anterior_a_la_compra(db, e, cuotas):
    antes = comprar(db, e, PRIMERA, "30000", cuotas=cuotas)
    despues = comprar(db, e, TARDIA, "60000", cuotas=cuotas)
    _pagar(db, e, PAGO_ATRASADO)
    assert _cuando(db, antes, despues) == [PAGO_ATRASADO, TARDIA]


def test_en_dolares_pagada_con_pesos(db, e):
    compra = comprar(db, e, TARDIA, "20", usd=True)
    # La compra en dólares va a la Visa en dólares, que tiene las mismas fechas
    pago_resumen_service.pagar_resumen_tarjeta(
        db, e["usuario"].id, e["visa_usd"].id, fecha_pago=PAGO_ATRASADO, billetera_id=e["usd"].id,
        fecha_resumen=VENCE, moneda=Moneda.USD)
    assert _cuando(db, compra) == [TARDIA]


@pytest.mark.parametrize("nueva,esperado", [
    (date(2026, 11, 10), [date(2026, 11, 10), TARDIA]),
    (date(2026, 12, 2), [date(2026, 12, 2)] * 2),
    (date(2026, 11, 1), [PRIMERA, TARDIA]),
])
def test_cambiar_la_fecha_del_pago(db, e, nueva, esperado):
    compras = comprar(db, e, PRIMERA, "30000"), comprar(db, e, TARDIA, "60000")
    _pagar(db, e, date(2026, 12, 5))
    assert _cuando(db, *compras) == [date(2026, 12, 5)] * 2
    transaccion_service.actualizar_transaccion(db, e["usuario"].id, _pago(db).id, TransaccionUpdate(fecha=nueva))
    assert _cuando(db, *compras) == esperado


def test_cambiar_el_monto_y_borrar_el_pago(db, e):
    """Pagado en parte cuentan al vencer; al completarlo, el día del pago pero nunca antes de la compra."""
    compras = comprar(db, e, PRIMERA, "30000"), comprar(db, e, TARDIA, "60000")
    _pagar(db, e, PAGO_ATRASADO, "80000")
    transaccion_service.actualizar_transaccion(
        db, e["usuario"].id, _pago(db).id, TransaccionUpdate(monto_total_pago=D("85000")))
    assert _cuando(db, *compras) == [VENCE, VENCE]
    transaccion_service.actualizar_transaccion(
        db, e["usuario"].id, _pago(db).id, TransaccionUpdate(monto_total_pago=D("90000")))
    assert _cuando(db, *compras) == [PAGO_ATRASADO, TARDIA]
    transaccion_service.eliminar_transaccion(db, e["usuario"].id, _pago(db).id)
    assert _cuando(db, *compras) == [VENCE, VENCE]


def test_el_reintegro_cuenta_con_su_compra(db, e):
    """Ni el reintegro ni la compra cuentan antes del 25/11, y los dos caen el mismo día."""
    compra = comprar(db, e, TARDIA, "60000")
    reintegro_service.registrar_o_actualizar_reintegro(db, e["usuario"].id, compra.id, D(9000), True, date(2026, 11, 27))
    _pagar(db, e, PAGO_ATRASADO)

    def fechas():
        db.expire_all()
        return {t.fecha for t in db.execute(
            select(Transaccion).where(Transaccion.es_cuota_hija.is_(True), Transaccion.tarjeta_id == e["tarjeta"].id)
        ).scalars()}

    assert fechas() == {TARDIA}
    # Corregirlo con el resumen ya pagado lo deja en el mismo lugar
    reintegro_service.registrar_o_actualizar_reintegro(db, e["usuario"].id, compra.id, D(8000), True, date(2026, 11, 27))
    assert fechas() == {TARDIA}


@pytest.mark.parametrize("nombre,se_ve", [
    ("Visa Galicia", "Visa Galicia"), ("•••• 1506", "1506"), ("Visa Santander 1234", "1234"), ("Oro", "Oro"),
    ("Naranja X", "Naranja X"), ("Visa 12345", "Visa 12345"), ("  Amex 0007 ", "0007"),
])
def test_la_descripcion_del_pago_nombra_la_tarjeta(db, e, nombre, se_ve):
    e["tarjeta"].nombre = nombre
    comprar(db, e, PRIMERA, "30000")
    _pagar(db, e, VENCE)
    assert _pago(db).descripcion == f"Pago resumen {se_ve}"


@pytest.mark.parametrize("tipo,texto", [
    ("cargos_banco", "Cargos del resumen Visa Galicia"), ("intereses", "Intereses del resumen Visa Galicia"),
    ("compras_no_cargadas", "Compras no cargadas - Resumen Visa Galicia"),
])
def test_la_descripcion_de_la_diferencia(db, e, tipo, texto):
    e["tarjeta"].nombre = "Visa Galicia"
    comprar(db, e, PRIMERA, "30000")
    _pagar(db, e, VENCE, "31000", diferencia_tipo=tipo, diferencia_categoria_id=e["salud"].id)
    assert texto in {t.descripcion for t in db.execute(select(Transaccion)).scalars()}
