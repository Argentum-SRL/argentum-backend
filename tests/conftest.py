"""
tests/conftest.py — Configuración global de pytest para Argentum.
"""
from __future__ import annotations

from datetime import date
import os
import sys

os.environ.setdefault("ENABLE_SCHEDULER", "false")
# En las pruebas la app nunca inicializa la base real ni precarga feriados al arrancar.
os.environ["INICIALIZAR_BASE_AL_ARRANCAR"] = "false"

import pytest
from tests.guarda_base import MENSAJE_BLOQUEO, base_permitida_para_pruebas
from tests.reloj import fijar_hoy

pytest_plugins = ["tests.plugin_reglas_texto"]


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "sin_reglas_texto: desactiva el control de textos WPP para este test",
    )
    url = os.environ.get("DATABASE_URL")
    if not url:
        from app.core.config import settings
        url = str(settings.DATABASE_URL)
    if not base_permitida_para_pruebas(url, os.environ):
        pytest.exit(MENSAJE_BLOQUEO, returncode=2)


@pytest.fixture(autouse=True)
def _fijar_hoy_si_entorno(monkeypatch):
    """Fija la fecha de prueba si ARGENTUM_HOY_PRUEBA trae una fecha AAAA-MM-DD."""
    valor = os.environ.get("ARGENTUM_HOY_PRUEBA", "").strip()
    if valor:
        fijar_hoy(monkeypatch, date.fromisoformat(valor))


def _session_local_prohibida(*args, **kwargs):
    """Reemplazo guardián que impide abrir SessionLocal real en tests fuera de tests/pg."""
    raise RuntimeError("SessionLocal real en un test")


@pytest.fixture(autouse=True)
def _guardian_session_local(request, monkeypatch):
    """Bloquea SessionLocal real en tests fuera de tests/pg."""
    ruta = str(request.path).replace("\\", "/")
    if "/tests/pg/" in ruta or ruta.endswith("/tests/pg"):
        return

    monkeypatch.setattr("app.core.database.SessionLocal", _session_local_prohibida)
    for nombre, mod in list(sys.modules.items()):
        if not nombre.startswith("app.") or mod is None:
            continue
        if hasattr(mod, "SessionLocal"):
            monkeypatch.setattr(mod, "SessionLocal", _session_local_prohibida)


    # Feriados sin base (09/12/2026): fuera de tests/pg, si un test no cargó los
    # feriados del año en la caché, se usan "sin feriados" en lugar de abrir la base
    # real. Así el resultado no depende de que tests/pg haya corrido antes.
    from app.services import dias_habiles_service as _dh

    _feriados_desde_base = _dh._obtener_feriados_db_sync

    def _feriados_sin_base_real(anio):
        try:
            return _feriados_desde_base(anio)
        except RuntimeError:
            return []

    monkeypatch.setattr(_dh, "_obtener_feriados_db_sync", _feriados_sin_base_real)
