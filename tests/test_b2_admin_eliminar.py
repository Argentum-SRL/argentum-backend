"""Pruebas de Parte N-2: mensaje de EMAIL_MISMATCH para cuentas con email y solo teléfono."""
from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.auth import get_current_admin_user
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.core.reglas_texto_web import problemas_texto_web
from app.core.security import get_password_hash
from app.main import app
from app.models.usuario import AuthProvider, EstadoUsuario, RolUsuario, Usuario


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture(autouse=True)
def _sin_rate_limit(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)


@pytest.fixture()
def entorno(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_local()

    admin = Usuario(
        id=uuid4(),
        email="admin_n2@argentum.app",
        nombre="Admin",
        apellido="Test",
        password_hash=get_password_hash("AdminPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.ADMIN,
        is_admin=True,
    )
    db.add(admin)
    db.commit()

    def _override_db():
        yield db

    prev_db = app.dependency_overrides.get(get_db)
    prev_admin = app.dependency_overrides.get(get_current_admin_user)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_admin_user] = lambda: admin

    try:
        with TestClient(app) as client:
            yield db, client
    finally:
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_admin is None:
            app.dependency_overrides.pop(get_current_admin_user, None)
        else:
            app.dependency_overrides[get_current_admin_user] = prev_admin
        db.close()
        engine.dispose()


def test_n2_mismatch_cuenta_con_email(entorno):
    db, client = entorno
    usr = Usuario(
        id=uuid4(),
        email="persona@argentum.app",
        nombre="Persona",
        apellido="Email",
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db.add(usr)
    db.commit()

    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{usr.id}",
        json={
            "email_confirmacion": "otro@argentum.app",
            "password_actual": "AdminPass123!",
        },
    )
    assert res.status_code == 400
    body = res.json()
    assert body["error"]["code"] == "EMAIL_MISMATCH"
    esperado = "El email ingresado no coincide con el de la cuenta a eliminar."
    assert body["error"]["message"] == esperado
    assert problemas_texto_web(esperado) == []


def test_n2_mismatch_cuenta_solo_telefono(entorno):
    db, client = entorno
    usr = Usuario(
        id=uuid4(),
        email=None,
        telefono="+5491177776666",
        telefono_normalizado="5491177776666",
        nombre="Solo",
        apellido="Telefono",
        auth_provider=AuthProvider.TELEFONO,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db.add(usr)
    db.commit()

    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{usr.id}",
        json={
            "email_confirmacion": "+5491100000000",
            "password_actual": "AdminPass123!",
        },
    )
    assert res.status_code == 400
    body = res.json()
    assert body["error"]["code"] == "EMAIL_MISMATCH"
    esperado = "El teléfono ingresado no coincide con el de la cuenta a eliminar."
    assert body["error"]["message"] == esperado
    assert problemas_texto_web(esperado) == []
