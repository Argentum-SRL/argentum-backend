# -*- coding: utf-8 -*-
"""
Reintegros de compras en dólares con tarjeta (28/12/2026): el gasto queda en lo que se pagó de verdad aunque el
reintegro cambie de lugar, y la plata puede volver en pesos a una cuenta en pesos.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.services import reintegro_service
from tests.test_dolares_pagados_con_pesos import Mixta, _varios_saldos  # noqa: F401
from tests.test_pago_parcial_un_pago import NOVIEMBRE, OCTUBRE, Vida
from tests.test_tarjeta_opciones import nueva_cuenta, saldo
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    _sqlite_compat,
    db,
    e,
    entorno,
)

ARS, USD = Moneda.ARS, Moneda.USD


def reintegrar(v, compra, monto=None, cuenta=None, pesos=None, destino="cuenta", dia=None):
    return reintegro_service.registrar_o_actualizar_reintegro(
        v.db, v.uid, compra.id, None if monto is None else D(monto), True, dia or compra.fecha, destino=destino,
        billetera_id=cuenta.id if cuenta else None, monto_pesos=None if pesos is None else D(pesos))


# ---------------------------------------------------------------- El gasto cuando el reintegro cambia de lugar

@pytest.fixture
def pagada(db, e):  # noqa: F811
    """Compró US$100, le devolvieron US$30 en ese resumen y pagó los US$70 con $91.000."""
    v = Mixta(db, e)
    v.compra = v.comprar(OCTUBRE, "100")
    v.reintegro(v.compra, "30")
    v.pago = v.con_pesos(OCTUBRE, "91000")
    assert (v.cuentan(v.compra), v.gastos()) == ([(D(130000), ARS)], (D(91000), 0))
    return v


def test_quitar_el_reintegro(pagada):
    reintegro_service.eliminar_reintegro(pagada.db, pagada.uid, pagada.compra.id)
    assert pagada.salieron_pesos() == D(91000)
    assert (pagada.cuentan(pagada.compra), pagada.gastos()) == ([(D(91000), ARS)], (D(91000), 0))


def test_pasar_el_reintegro_a_una_cuenta(pagada):
    cuenta = nueva_cuenta(pagada, moneda=USD)
    reintegrar(pagada, pagada.compra, "30", cuenta)
    assert (pagada.cuentan(pagada.compra), saldo(pagada, cuenta)) == ([(D(91000), ARS)], D(1030))
    reintegrar(pagada, pagada.compra, "30", destino="resumen")  # y de vuelta
    assert saldo(pagada, cuenta) == D(1000)
    assert pagada.salieron_pesos() == D(91000)


def test_borrar_el_reintegro_desde_los_movimientos(pagada):
    espejo = pagada.db.scalars(select(Transaccion).where(
        Transaccion.reintegro_de_id == pagada.compra.id, Transaccion.es_cuota_hija.is_(False))).one()
    pagada.borrar(espejo)
    assert pagada.gastos() == (D(91000), 0)


# ---------------------------------------------------------------- Volvió en pesos

def espejo(v, compra):
    v.db.expire_all()
    return v.db.scalars(select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)).one()


def test_pagada_con_pesos(db, e):  # noqa: F811
    """US$100 que salieron $130.000 y $26.000 de promo en la cuenta: gastó $104.000."""
    v = Mixta(db, e)
    compra, cuenta = v.comprar(OCTUBRE, "100"), nueva_cuenta(v)
    v.con_pesos(OCTUBRE, "130000")
    reintegrar(v, compra, cuenta=cuenta, pesos="26000")
    assert (saldo(v, cuenta), v.gastos(), v.deuda()) == (D(27000), (D(104000), 0), 0)
    r = compra.reintegro
    assert (r["monto"], r["moneda"], r["monto_pesos"], r["destino"], r["billetera_id"]) == (
        D(20), USD, D(26000), "cuenta", cuenta.id)
    es = espejo(v, compra)
    assert (es.monto, es.moneda, es.moneda_original) == (D(-26000), ARS, None)
    reintegro_service.eliminar_reintegro(db, v.uid, compra.id)
    assert (saldo(v, cuenta), v.gastos()) == (D(1000), (D(130000), 0))


def test_todavia_sin_pagar(db, e):  # noqa: F811
    """La promo llegó antes de pagar el resumen: se debe todo, y al pagar no cambia lo que volvió."""
    v = Mixta(db, e)
    compra, cuenta = v.comprar(OCTUBRE, "100"), nueva_cuenta(v)
    v.dolar(compra.fecha, "1000")
    reintegrar(v, compra, cuenta=cuenta, pesos="26000")
    assert (saldo(v, cuenta), v.deuda(), compra.reintegro["monto"]) == (D(27000), D(100), D(20))
    v.con_pesos(OCTUBRE, "130000")
    assert (v.gastos(), v.deuda(), saldo(v, cuenta)) == ((D(104000), 0), 0, D(27000))


def test_corregir_los_pesos_y_cambiar_de_lugar(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra, pesos, dolares = v.comprar(OCTUBRE, "100"), nueva_cuenta(v), nueva_cuenta(v, "Caja", USD)
    v.con_pesos(OCTUBRE, "130000")
    reintegrar(v, compra, cuenta=pesos, pesos="26000")
    reintegrar(v, compra, cuenta=pesos, pesos="13000")
    assert (saldo(v, pesos), compra.reintegro["monto"]) == (D(14000), D(10))
    reintegrar(v, compra, "10")  # guardar sin tocar nada lo deja igual
    assert (saldo(v, pesos), compra.reintegro["monto_pesos"]) == (D(14000), D(13000))
    reintegrar(v, compra, "10", dolares)
    assert (saldo(v, pesos), saldo(v, dolares), compra.reintegro["monto_pesos"]) == (D(1000), D(1010), None)


@pytest.mark.parametrize("pesos, mensaje", [
    (None, "Decinos cuántos pesos te devolvieron."),
    ("0", "El reintegro tiene que ser mayor a cero."),
    ("130000.01", "El reintegro no puede ser mayor que la compra."),
])
def test_montos_que_no_van(db, e, pesos, mensaje):  # noqa: F811
    v = Mixta(db, e)
    compra, cuenta, dolares = v.comprar(OCTUBRE, "100"), nueva_cuenta(v), nueva_cuenta(v, "Caja", USD)
    v.con_pesos(OCTUBRE, "130000")
    reintegrar(v, compra, "5", dolares)
    with pytest.raises(HTTPException) as error:
        reintegrar(v, compra, "5", cuenta, pesos)
    assert (error.value.status_code, error.value.detail) == (400, mensaje)
    db.rollback()
    assert (saldo(v, cuenta), saldo(v, dolares)) == (D(1000), D(1005))  # el que estaba no se pierde


def test_todo_devuelto_en_pesos(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra, cuenta = v.comprar(OCTUBRE, "33.33"), nueva_cuenta(v)
    v.con_pesos(OCTUBRE, "43210.99")
    reintegrar(v, compra, cuenta=cuenta, pesos="43210.99")
    assert (v.gastos(), compra.reintegro["monto"]) == ((0, 0), D("33.33"))


def test_en_cuotas_con_una_sola_pagada(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra, cuenta = v.comprar(OCTUBRE, "300", cuotas=3), nueva_cuenta(v)
    v.con_pesos(OCTUBRE, "130000")
    reintegrar(v, compra, cuenta=cuenta, pesos="13000")
    assert (saldo(v, cuenta), compra.reintegro["monto"], v.deuda()) == (D(14000), D(10), D(200))
    v.con_pesos(NOVIEMBRE, "140000")
    assert (saldo(v, cuenta), v.deuda()) == (D(14000), D(100))


def test_una_compra_en_pesos_no_cambia(db, e):  # noqa: F811
    v = Vida(db, e)
    compra, cuenta = v.comprar(OCTUBRE, "10000"), nueva_cuenta(v)
    reintegrar(v, compra, "2000", cuenta, pesos="999")
    assert (saldo(v, cuenta), compra.reintegro["monto_pesos"]) == (D(3000), None)
    with pytest.raises(HTTPException) as error:
        reintegrar(v, compra, "2000", e["usd"], pesos="999")
    assert error.value.detail == "Elegí una cuenta en pesos."
    db.rollback()


def test_rutas(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra, otra, cuenta = v.comprar(OCTUBRE, "100"), v.comprar(OCTUBRE, "50", dias=1), nueva_cuenta(v)
    v.con_pesos(OCTUBRE, "195000")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: e["usuario"]
    try:
        web = TestClient(app)
        datos = {"recibido": True, "fecha_recibido": compra.fecha.isoformat(), "destino": "cuenta",
                 "billetera_id": str(cuenta.id)}
        r = web.put(f"/transacciones/{compra.id}/reintegro", json={**datos, "monto_pesos": 26000})
        assert r.status_code == 200, r.text
        reintegro = r.json()["reintegro"]
        assert (reintegro["monto"], reintegro["moneda"], reintegro["monto_pesos"]) == (20, "USD", 26000)
        sin_monto = web.put(f"/transacciones/{compra.id}/reintegro", json={"recibido": True, "destino": "resumen"})
        assert (sin_monto.status_code, sin_monto.json()["error"]["message"]) == (
            400, "Ingresá el monto del reintegro.")
        # La próxima vez propone la misma cuenta
        opciones = web.get(f"/transacciones/{otra.id}/reintegro/resumen").json()
        assert (opciones["destino"], opciones["billetera_id"]) == ("cuenta", str(cuenta.id))
        movimientos = web.get("/movimientos", params={"limit": 50})
        assert movimientos.status_code == 200, movimientos.text
        info = [x["reintegro"] for x in movimientos.json()["items"] if x.get("reintegro")]
        assert info and all((i["moneda"], i["monto_pesos"]) == ("USD", 26000) for i in info)
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_dia_del_reintegro(db, e):  # noqa: F811
    """Los pesos cuentan el día que llegaron, no el de la compra."""
    v = Mixta(db, e)
    compra, cuenta = v.comprar(OCTUBRE, "100"), nueva_cuenta(v)
    v.con_pesos(OCTUBRE, "130000")
    dia = v.vencs[OCTUBRE] + timedelta(days=3)
    reintegrar(v, compra, cuenta=cuenta, pesos="26000", dia=dia)
    assert (espejo(v, compra).fecha, v.gastos(dia, dia)) == (dia, (D(-26000), 0))
