"""
tests/test_vd_validaciones_wpp.py — VD por WhatsApp: el plazo fijo de menos de 30 días no se
propone (el bot contesta la regla en una línea). El apartado con un nombre ya usado lo cubre
test_vc4d_wpp_inversiones::test_ap3 (ahora con la regla única de contenedores_service).
"""
from __future__ import annotations

from sqlalchemy import func, select

from app.models.billetera import Billetera
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.services.plazo_fijo_service import TEXTO_PLAZO_MINIMO, TEXTO_PLAZO_MAXIMO
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _enviar,
    _escenario,
    _ia,
    _entorno_seguro,
    db_fixture,
)
from tests.test_vc4d_wpp_inversiones import NADA
from tests.wpp_familias_helpers import instalar_enviados

_ = (_FIXTURES, _entorno_seguro, db_fixture)


def _cantidad(db) -> int:
    return db.execute(select(func.count()).select_from(Billetera)).scalar_one()


def test_vdw1_plazo_fijo_de_15_dias(db, monkeypatch):
    """VDW.1: "a 15 días" contesta la regla de los 30 días y no deja nada pendiente ni creado."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad(db)
    _enviar(TEL, "hice un plazo fijo de 500000 en santander a 15 días al 30%")
    assert enviados[-1] == TEXTO_PLAZO_MINIMO
    _enviar(TEL, "sí")
    assert _cantidad(db) == antes


def test_vdw2_textos_cortos():
    """VDW.2: los textos nuevos que puede mandar el bot cumplen las reglas de WhatsApp."""
    for texto in (TEXTO_PLAZO_MINIMO, TEXTO_PLAZO_MAXIMO):
        assert problemas_texto_wpp(texto) == []
        assert len(texto) <= 90
