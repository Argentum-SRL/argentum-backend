# -*- coding: utf-8 -*-
"""
tests/test_modal_bienvenida.py — Verificación de mostrar_modal_bienvenida con tarjeta_perfil.
"""
from __future__ import annotations

import pytest

from app.core.database import Base
from app.services.perfil_financiero_service import tarjeta_perfil
from tests.personas_r import (
    HOY_R,
    armar_pc,
    armar_pd,
    configurar_sqlite_compat,
    crear_sesion_sqlite,
    limpiar_sqlite_compat,
    parchear_hoy,
)


@pytest.fixture(autouse=True)
def _entorno_mb(monkeypatch):
    had_sqlite = configurar_sqlite_compat(monkeypatch)
    parchear_hoy(monkeypatch, HOY_R)
    yield
    limpiar_sqlite_compat(had_sqlite)


@pytest.fixture(name="db")
def db_fixture():
    engine, db = crear_sesion_sqlite()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_modal_bienvenida_pd_sin_datos(db):
    pd = armar_pd(db)
    res = tarjeta_perfil(db, pd, hoy=HOY_R)
    assert res["mostrar"] is False
    assert res["mostrar_modal_bienvenida"] is False


def test_modal_bienvenida_pc_primera_vez(db):
    pc = armar_pc(db, modal_visto=False)
    res = tarjeta_perfil(db, pc, hoy=HOY_R)
    assert res["mostrar"] is True
    assert res["mostrar_modal_bienvenida"] is True


def test_modal_bienvenida_pc_ya_visto(db):
    pc = armar_pc(db, modal_visto=True)
    res = tarjeta_perfil(db, pc, hoy=HOY_R)
    assert res["mostrar"] is True
    assert res["mostrar_modal_bienvenida"] is False
