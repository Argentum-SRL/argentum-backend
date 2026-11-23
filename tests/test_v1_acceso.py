# -*- coding: utf-8 -*-
"""tests/test_v1_acceso.py — TA1: herramientas accesibles para cualquier usuario activo."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import sqlite3
import uuid
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import crear_access_token
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.main import app
from app.models.expectativa_inflacion import ExpectativaInflacion
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.utils.fecha import TZ_ARGENTINA

HOY_FIJO = date(2026, 11, 17)


@pytest.fixture(autouse=True)
def _compat_y_fecha(monkeypatch):
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid = types.Uuid.bind_processor

    def _safe_uuid(self, dialect):
        proc = orig_uuid(self, dialect)
        if proc is None:
            return None

        def process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return process

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    monkeypatch.setattr(limiter, "enabled", False)

    for mod in (
        "app.utils.fecha",
        "app.services.tools_service",
        "app.services.inflacion_esperada_service",
        "app.services.conveniencia_motor",
        "app.services.permitirse_service",
        "app.services.fin_de_mes_service",
        "app.services.frescura_service",
        "app.services.compromisos_service",
        "app.services.ingreso_habitual_service",
        "app.services.definiciones_service",
        "app.services.pagos_proximos_service",
        "app.services.dolar_service",
    ):
        monkeypatch.setattr(f"{mod}.hoy_argentina", lambda: HOY_FIJO, raising=False)

    yield

    if not had_sqlite:
        if (
            hasattr(JSONB, "_compiler_dispatcher")
            and hasattr(JSONB._compiler_dispatcher, "specs")
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture(name="db")
def db_fixture():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={
            "check_same_thread": False,
        },
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_cls()
    for m_idx in range(1, 13):
        anio = HOY_FIJO.year + (HOY_FIJO.month + m_idx - 1) // 12
        mes = (HOY_FIJO.month + m_idx - 1) % 12 + 1
        db.add(
            ExpectativaInflacion(
                relevamiento="2026-10",
                periodo=f"{anio:04d}-{mes:02d}",
                valor=Decimal("2.0"),
            )
        )
    db.commit()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_ta1_usuario_no_admin_accede_herramientas(db: Session):
    usuario = Usuario(
        id=uuid4(),
        email="comun_v1@argentum.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        is_admin=False,
        fecha_registro=datetime(2026, 3, 1, 10, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(usuario)
    db.commit()

    token = crear_access_token(usuario.id, is_admin=False)
    headers = {
        "Authorization": f"Bearer {token}",
    }

    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            r1 = client.get("/api/v1/tools/inflacion-esperada", headers=headers)
            assert r1.status_code not in (401, 403), r1.text
            assert r1.status_code == 200

            r2 = client.get("/api/v1/tools/financial-context", headers=headers)
            assert r2.status_code not in (401, 403), r2.text
            assert r2.status_code == 200

            r3 = client.post(
                "/api/v1/tools/can-afford",
                headers=headers,
                json={
                    "precio_total": 100000,
                    "modo": "contado",
                    "cantidad_cuotas": 1,
                },
            )
            assert r3.status_code not in (401, 403), r3.text
            assert r3.status_code == 200

            r4 = client.post(
                "/api/v1/tools/installment-convenience",
                headers=headers,
                json={
                    "precio_contado": 500000,
                    "cantidad_cuotas": 12,
                    "valor_cuota": 50000,
                },
            )
            assert r4.status_code not in (401, 403), r4.text
            assert r4.status_code == 200
    finally:
        app.dependency_overrides.clear()
