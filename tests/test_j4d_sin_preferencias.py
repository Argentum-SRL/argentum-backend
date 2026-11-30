"""Pruebas de eliminación de Preferencias de Notificaciones (fase_j4d)."""

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import politica_notificaciones
from app.core.config import settings
from app.core.database import Base
from app.core.security import get_password_hash
from app.models.usuario import AuthProvider, Moneda, Usuario
from app.routers.notificaciones import obtener_configuracion
from app.schemas.configuracion_notificacion import ConfiguracionNotificacionRead


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def db_session():
    """Sesión SQLite en memoria aislada para probar obtener_configuracion."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _crear_usuario(db):
    usuario = Usuario(
        id=uuid.uuid4(),
        email=f"sp_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Prueba",
        apellido="J4D",
        password_hash=get_password_hash("Password123!"),
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
        email_verificado=True,
    )
    db.add(usuario)
    db.commit()
    db.refresh(usuario)
    return usuario


def test_sp1_configuracion_sin_whatsapp_tipos_activos(db_session):
    """SP.1: GET /notificaciones/configuracion no expone whatsapp_tipos_activos."""
    usuario = _crear_usuario(db_session)
    res = obtener_configuracion(db=db_session, usuario=usuario)
    assert not hasattr(res, "whatsapp_tipos_activos")
    assert "whatsapp_tipos_activos" not in ConfiguracionNotificacionRead.model_fields


def test_sp2_politica_sin_calcular_whatsapp_tipos_activos(monkeypatch):
    """SP.2: se eliminó calcular_whatsapp_tipos_activos y plantillas_activas sigue igual."""
    assert not hasattr(politica_notificaciones, "calcular_whatsapp_tipos_activos")
    monkeypatch.setattr(
        settings,
        "WHATSAPP_PLANTILLAS_ACTIVAS",
        "resumen_ciclo,alerta_cambio_email,alerta_cambio_contrasena",
    )
    esperadas = {
        "resumen_ciclo",
        "alerta_cambio_email",
        "alerta_cambio_contrasena",
    }
    assert politica_notificaciones.plantillas_activas() == esperadas
