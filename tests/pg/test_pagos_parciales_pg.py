"""Pagos parciales seguidos de la tarjeta en PostgreSQL (montos y único saldo activo por resumen de verdad)."""
from datetime import date

import pytest

from tests.reloj import fijar_hoy
from tests.test_pago_resumen_diferencia import mezclar_con_diferencias
from tests.test_pago_resumen_editar import mezclar_con_ediciones
from tests.test_pagos_parciales_resumen import ARS, USD, Caso, D
from tests.test_pagos_resumen_borrar import mezclar


@pytest.mark.parametrize("moneda", [ARS, USD], ids=["pesos", "dolares"])
def test_pagos_parciales_seguidos_pg(db, monkeypatch, moneda):
    fijar_hoy(monkeypatch, date(2030, 6, 1))
    caso = Caso(db)
    for n in range(4):
        caso.compra(n, "100000.55", moneda)
    historia = []
    for n in (0, 1, 1, 2, 3):
        antes, debe = caso.foto(), caso.deuda(moneda, n)
        historia.append((caso.pagar(n, "40000.10", moneda), antes))
        assert caso.deuda(moneda, n) == debe - D("40000.10")
    assert caso.saldos(moneda) == [(1, D("0.60")), (2, D("100000.55")), (3, D("100000.55"))]
    for hecho, antes in reversed(historia):
        caso.borrar(hecho)
        assert caso.foto() == antes


@pytest.mark.parametrize("semilla", range(100, 106))
def test_cargar_y_borrar_en_cualquier_orden_pg(db, monkeypatch, semilla):
    fijar_hoy(monkeypatch, date(2030, 6, 1))
    mezclar(db, semilla)


@pytest.mark.parametrize("semilla", range(100, 106))
def test_editar_en_cualquier_orden_pg(db, monkeypatch, semilla):
    fijar_hoy(monkeypatch, date(2030, 6, 1))
    mezclar_con_ediciones(db, semilla, con_devoluciones=semilla % 2 == 1)


@pytest.mark.parametrize("semilla", range(100, 108))
def test_editar_de_mas_en_cualquier_orden_pg(db, monkeypatch, semilla):
    """Lo que sobra se mide y se deshace adentro de la misma operación (SAVEPOINT de verdad)."""
    fijar_hoy(monkeypatch, date(2030, 6, 1))
    mezclar_con_diferencias(db, semilla, con_devoluciones=semilla % 2 * 0.5)
