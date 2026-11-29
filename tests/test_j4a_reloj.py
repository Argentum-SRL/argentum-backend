# -*- coding: utf-8 -*-
"""
Pruebas del reloj de prueba y del guardián de SessionLocal (TR.1, TR.2, TG.1).
"""
from __future__ import annotations

from datetime import date

import pytest

from app.routers.whatsapp import parsers
from app.services import rate_limit_service
from tests.reloj import fijar_hoy


def test_tr1_fecha_dentro_de_60_dias(monkeypatch) -> None:
    """TR.1: con hoy fijado en 15/10/2026, 23/09/2026 se acepta sin aviso."""
    fijar_hoy(monkeypatch, date(2026, 10, 15))
    assert parsers._resolver_y_validar_fecha("2026-09-23") == (date(2026, 9, 23), None)


def test_tr2_fecha_fuera_de_60_dias(monkeypatch) -> None:
    """TR.2: con hoy fijado en 28/11/2026, 23/09/2026 cae en hoy con aviso."""
    fijar_hoy(monkeypatch, date(2026, 11, 28))
    assert parsers._resolver_y_validar_fecha("2026-09-23") == (
        date(2026, 11, 28),
        "Solo anoto hasta 60 días para atrás: va con fecha de hoy.",
    )


def test_tg1_guardian_bloquea_session_local() -> None:
    """TG.1: llamar a SessionLocal real fuera de tests/pg lanza RuntimeError."""
    with pytest.raises(RuntimeError, match="SessionLocal real en un test"):
        rate_limit_service.SessionLocal()
