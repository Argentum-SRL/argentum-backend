# -*- coding: utf-8 -*-
"""Aguinaldo esperado cuando el sueldo se carga en Trabajo sin subcategoría."""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from app.services import dias_habiles_service
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401

MILLON = D("1000000")


@pytest.fixture(autouse=True)
def feriados_fijos(_compat):  # noqa: F811
    """Fija los feriados de prueba en memoria."""
    cache_anterior = {
        anio: list(fechas)
        for anio, fechas in dias_habiles_service._feriados_cache.items()
    }
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2029):
        dias_habiles_service._feriados_cache[anio] = [
            fecha for fecha in FERIADOS if fecha.year == anio
        ]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_anterior)


def test_aguinaldo_con_sueldo_en_trabajo_sin_subcategoria(db, monkeypatch):  # noqa: F811
    """Trabajo sin subcategoría da aguinaldo; otra categoría sin subcategoría, no."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)

    con_trabajo = Persona(db).cobra(
        *[(date(2026, mes, 5), MILLON) for mes in range(6, 13)],
        cat="Trabajo",
        sub=None,
    )
    con_trabajo.cobra((date(2026, 6, 30), D("500000")), cat="Trabajo", sub="Aguinaldo")
    res_ok = con_trabajo.fin_de_mes(hoy)
    assert res_ok.ingreso_esperado == D("500000")
    assert res_ok.cobros_ars == ((date(2026, 12, 24), D("500000")),)

    otra_cat = Persona(db).cobra(
        *[(date(2026, mes, 5), MILLON) for mes in range(6, 13)],
        cat="Inversiones",
        sub=None,
    )
    otra_cat.cobra((date(2026, 6, 30), D("500000")), cat="Trabajo", sub="Aguinaldo")
    res_no = otra_cat.fin_de_mes(hoy)
    assert res_no.ingreso_esperado == D("0")
    assert res_no.cobros_ars == ()
