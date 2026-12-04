"""Prueba de simulación con avance (MW.3); Parte C (PA.1-PA.5, MW.1-MW.2) NO HECHO.

Nota: Parte C (POST /goals/{id}/pase y límites web) quedó NO HECHO y deshecha a mano
porque tests/test_j4a_estaticos.py:174 (test_tc9_idempotencia_operar_usa_commit_false)
exige exactamente 8 llamadas a idempotencia_service.ejecutar en app/routers/*.py y
la ruta nueva sumaba la 9.ª. Se conserva MW.3 para simular_movimiento (Parte D).
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
import sqlite3
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app as fastapi_app
from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.meta import Meta
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.schemas.meta import MetaCreate
from app.services import dolar_service, meta_service, metas_cuentas_service
from app.utils.fecha import TZ_ARGENTINA, hoy_argentina


def _dec(valor) -> Decimal:
    """Convierte un monto numérico del JSON a Decimal con 2 decimales."""
    return Decimal(str(valor)).quantize(Decimal("0.01"))


@pytest.fixture(autouse=True)
def _prohibir_red_dolar(monkeypatch):
    """Impide llamadas a internet o a la cotización de referencia."""

    def _prohibido_dolar(*_args, **_kwargs):
        raise AssertionError("No debía consultarse la cotización del dólar.")

    monkeypatch.setattr(
        meta_service, "_obtener_cotizacion_referencia_meta", _prohibido_dolar
    )
    monkeypatch.setattr(
        dolar_service, "get_cotizaciones_dolar", _prohibido_dolar
    )


@pytest.fixture
def db_sqlite(monkeypatch):
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_proc = sa_types.Uuid.bind_processor

    def _safe_uuid_proc(self, dialect):
        proc = orig_uuid_proc(self, dialect)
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

    monkeypatch.setattr(sa_types.Uuid, "bind_processor", _safe_uuid_proc)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = session_local()
    try:
        yield session
    finally:
        fastapi_app.dependency_overrides.clear()
        session.close()
        engine.dispose()
        if not had_sqlite:
            specs = getattr(
                getattr(JSONB, "_compiler_dispatcher", None), "specs", None
            )
            if isinstance(specs, dict):
                specs.pop("sqlite", None)


def _crear_usuario(db: Session, sufijo: str) -> Usuario:
    """Crea un usuario activo en la sesión de prueba."""
    u = Usuario(
        id=uuid.uuid4(),
        email=f"vc3b_sim_{sufijo}_{uuid.uuid4().hex[:6]}@test.com",
        nombre=f"Usuario {sufijo}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        is_admin=False,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _cliente_con_usuario(db: Session, user: Usuario) -> TestClient:
    """Construye TestClient con dependencias de BD y usuario sobreescritas."""

    def _override_db():
        yield db

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(fastapi_app)


def _armar_viaje_con_reserva(
    db: Session,
) -> tuple[Usuario, Billetera, Meta]:
    """Crea P1 con Galicia, Reserva y Viaje (ARS 500.000) unida a Reserva."""
    p1 = _crear_usuario(db, "p1")
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(10, 0), tzinfo=TZ_ARGENTINA)

    galicia = Billetera(
        usuario_id=p1.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0,
    )
    db.add(galicia)
    db.flush()

    reserva = Billetera(
        usuario_id=p1.id,
        nombre="Reserva",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("30000.00"),
        saldo_actual=Decimal("30000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0 + timedelta(minutes=1),
    )
    db.add(reserva)
    db.commit()
    db.refresh(galicia)
    db.refresh(reserva)

    viaje = meta_service.crear_meta(
        db,
        p1.id,
        MetaCreate(
            nombre="Viaje",
            monto_objetivo=Decimal("500000.00"),
            moneda=Moneda.ARS,
        ),
    )
    metas_cuentas_service.unir_cuenta(db, p1.id, viaje.id, reserva.id, None)
    db.refresh(viaje)
    return p1, galicia, viaje


def test_mw3_simular_movimiento_usa_avance(db_sqlite: Session):
    """MW.3: simular-movimiento parte del avance de la meta con cuentas."""
    p1, galicia, viaje = _armar_viaje_con_reserva(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, p1)

    resp = client.get(
        f"/goals/{viaje.id}/simular-movimiento",
        params={
            "monto": "10000",
            "billetera_id": str(galicia.id),
            "tipo": "aporte",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert _dec(data["monto_actual_despues"]) == Decimal("40000.00")
    assert data["porcentaje_despues"] == 8
