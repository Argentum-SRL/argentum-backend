# -*- coding: utf-8 -*-
"""
Corregir o borrar un pago viejo de un resumen que quedó con un resto antes de prender el débito (Postgres).

Pagó octubre entero, cargó una compra olvidada y pagó una parte: falta un resto que ya venció. Corregir cualquiera
de esos pagos mueve ese resto lo mismo que la plata, con el débito automático prendido o apagado.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tests.reloj import fijar_hoy
from tests.test_credito_1_cuota_resumen import _sqlite_compat  # noqa: F401  (fixture compartida)
from tests.test_debito_automatico_tarjeta import correr, prender
from tests.test_pago_parcial_un_pago import NOVIEMBRE, OCTUBRE, Vida
from tests.test_tarjeta_un_pago_modulos import e, entorno  # noqa: F401  (fixtures compartidas)


@pytest.fixture
def db(pg_engine):
    """Todo el caso corre adentro de una transacción que al final se deshace: el siguiente arranca limpio."""
    with pg_engine.connect() as conexion:
        transaccion = conexion.begin()
        sesion = Session(bind=conexion, autoflush=False, join_transaction_mode="create_savepoint")
        try:
            yield sesion
        finally:
            sesion.close()
            transaccion.rollback()


@pytest.mark.parametrize("prende", [False, True], ids=["apagado", "prendido"])
@pytest.mark.parametrize(
    "que", ["corregir", "corregir_mas", "corregir_un_centavo", "borrar_1", "borrar_2", "borrar_compra"]
)
def test_compra_olvidada_y_pago_corregido_pg(db, e, monkeypatch, prende, que):  # noqa: F811
    v = Vida(db, e)
    fijar_hoy(monkeypatch, v.vencs[OCTUBRE] + timedelta(days=5))
    v.comprar(OCTUBRE, "50000")
    p1 = v.pagar(OCTUBRE)
    olvidada = v.comprar(OCTUBRE, "10000", dias=1)
    p2 = v.pagar(OCTUBRE, "6000")
    v.comprar(NOVIEMBRE, "20000")
    if prende:
        prender(v)

    if que == "corregir":
        v.editar(p1, "45000")
        debe = D(9000)
    elif que == "corregir_mas":
        v.editar(p1, "53000")
        debe = D(1000)
    elif que == "corregir_un_centavo":
        v.editar(p1, "49999.99")
        debe = D("4000.01")
    elif que == "borrar_1":
        v.borrar(p1)
        debe = D(54000)
    elif que == "borrar_2":
        v.borrar(p2)
        debe = D(10000)
    else:
        v.borrar(olvidada)
        debe = None

    antes = v.deuda()
    if debe is not None:
        assert antes == debe + D(20000)
    if prende:
        correr(v, monkeypatch, v.vencs[NOVIEMBRE])
        assert v.deuda() == antes - D(20000)
