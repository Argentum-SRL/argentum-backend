"""
tests/test_fase6_mantenimiento.py — fase_6_mantenimiento (16/12/2026).
M1-M2: saludar con una operación a medias ya no la cierra.
M3-M4: ningún modelo de OpenAI con fecha de apagado queda escrito en el código.
"""
from __future__ import annotations

import ast
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.routers.whatsapp.db_lookups import _buscar_slot_filling_activo
from app.routers.whatsapp.handlers_confirmaciones import manejar_saludo
from tests.wpp_familias_helpers import (
    _crear_conv_propuesta,
    _crear_escenario_base,
    _fijar_hoy,
    aplicar_compat_sqlite,
    crear_db_sqlite,
    instalar_enviados,
)

RAIZ = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _compat_sqlite(monkeypatch):
    aplicar_compat_sqlite(monkeypatch)


@pytest.fixture(name="db", scope="function")
def db_fixture(monkeypatch):
    session = crear_db_sqlite(monkeypatch)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(name="enviados")
def enviados_fixture(monkeypatch):
    return instalar_enviados(monkeypatch)


def _con_operacion_a_medias(db: Session, monkeypatch, estado: dict):
    hoy = date(2026, 11, 16)
    _fijar_hoy(monkeypatch, hoy)
    u = _crear_escenario_base(db, hoy)["usuario"]
    _crear_conv_propuesta(db, u, "slot_filling", {}, slot_activo=True, slot_estado=estado)
    previa = _buscar_slot_filling_activo(u.id, db)
    assert previa is not None
    return u, previa


def test_m1_saludo_con_monto_deja_la_operacion_abierta(db: Session, enviados, monkeypatch):
    estado = {"monto": 4000, "categoria": "Alimentación > Kiosco", "moneda": "ARS"}
    u, previa = _con_operacion_a_medias(db, monkeypatch, estado)

    for _ in range(2):
        assert manejar_saludo("hola", u, db, u.telefono) is True
        assert enviados[-1] == (
            "¡Hola! Quedó a medias anotar $4.000 en Kiosco.\n"
            "Contestá la pregunta de arriba o mandame otro gasto."
        )
        abierta = _buscar_slot_filling_activo(u.id, db)
        assert abierta is not None and abierta.id == previa.id
        assert abierta.accion_ejecutada is None
        assert abierta.slot_filling_estado == estado


def test_m2_saludo_sin_monto_deja_la_operacion_abierta(db: Session, enviados, monkeypatch):
    u, previa = _con_operacion_a_medias(db, monkeypatch, {"categoria": "Alimentación > Kiosco"})

    assert manejar_saludo("hola", u, db, u.telefono) is True
    assert enviados[-1] == (
        "¡Hola! Mandame un gasto, como _gasté 5000 en el kiosco_, o preguntá _cuánta plata tengo_."
    )
    abierta = _buscar_slot_filling_activo(u.id, db)
    assert abierta is not None and abierta.id == previa.id


def test_m3_modelos_por_defecto_vigentes():
    campos = Settings.model_fields
    assert campos["OPENAI_MODEL"].default == "gpt-6-luna"
    assert campos["OPENAI_MODEL_DOCUMENTOS"].default == "gpt-6-luna"
    assert campos["OPENAI_MODEL_AUDIO"].default == "gpt-transcribe"


def test_m4_ninguna_llamada_con_modelo_escrito_a_mano():
    encontrados: list[str] = []
    for archivo in sorted((RAIZ / "app").rglob("*.py")):
        arbol = ast.parse(archivo.read_text(encoding="utf-8-sig"))
        for nodo in ast.walk(arbol):
            if not isinstance(nodo, ast.Call):
                continue
            for kw in nodo.keywords:
                if (
                    kw.arg == "model"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    encontrados.append(f"{archivo.relative_to(RAIZ).as_posix()}:{nodo.lineno}")
    assert encontrados == []
