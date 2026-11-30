"""Pruebas del cambio de email con confirmación por link (CE.1 a CE.12)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import uuid

from fastapi import HTTPException
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage
import pytest
from sqlalchemy import create_engine, select, types
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

if not hasattr(JSONB, "_compiler_dispatcher") or (
    "sqlite" not in JSONB._compiler_dispatcher.specs
):
    @compiles(JSONB, "sqlite")
    def compile_jsonb_sqlite(type_, compiler, **kw):
        return "TEXT"

from app.core.config import settings
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.core.security import get_password_hash
from app.main import app as fastapi_app
from app.models.codigo_verificacion import CodigoVerificacion
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.usuario import AuthProvider, Moneda, Usuario
from app.schemas.usuario import EditarEmail
from app.services import cambio_email_service, email_service, notificacion_despacho_service
from app.services.cambio_email_service import (
    TIPO_CAMBIO_EMAIL,
    confirmar_cambio_email,
    solicitar_cambio_email,
)

_BASE_UTC = datetime(2026, 11, 20, 15, 0, 0, tzinfo=timezone.utc)
_RAIZ_BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _compat_sqlite_uuid(monkeypatch):
    """Adaptador de UUID para SQLite en memoria."""
    orig_bind = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        if dialect.name == "sqlite":
            return lambda value: (
                value.hex
                if isinstance(value, uuid.UUID)
                else (uuid.UUID(str(value)).hex if value else None)
            )
        return orig_bind(self, dialect)

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    yield


@pytest.fixture
def entorno(monkeypatch):
    """Sesión SQLite, usuarios U/V y mocks de mail, tokens, reloj y despacho."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_local()

    mails: list[tuple[str, str, str]] = []
    despachos: list[uuid.UUID] = []
    reloj = {"ahora": _BASE_UTC}
    tokens = iter(["tok_fijo_1", "tok_fijo_2", "tok_fijo_3"])

    def _fake_enviar(destinatario: str, asunto: str, cuerpo: str, cuerpo_html=None) -> bool:
        mails.append((destinatario, asunto, cuerpo))
        return True

    def _fake_despachar(_db, notif_id):
        despachos.append(notif_id)

    monkeypatch.setattr(email_service, "_enviar_email", _fake_enviar)
    monkeypatch.setattr(
        cambio_email_service.secrets,
        "token_urlsafe",
        lambda _n=32: next(tokens),
    )
    monkeypatch.setattr(cambio_email_service, "_ahora", lambda: reloj["ahora"])
    monkeypatch.setattr(
        notificacion_despacho_service,
        "despachar_inmediata",
        _fake_despachar,
    )

    usuario_u = Usuario(
        id=uuid.uuid4(),
        nombre="Ana",
        apellido="Prueba",
        email="ana@prueba.com",
        email_verificado=True,
        password_hash=get_password_hash("ClaveVieja123"),
        password_configurada=True,
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
    )
    usuario_v = Usuario(
        id=uuid.uuid4(),
        nombre="Vera",
        apellido="Otra",
        email="otra@prueba.com",
        email_verificado=True,
        password_hash=get_password_hash("OtraClave123"),
        password_configurada=True,
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
    )
    db.add_all([usuario_u, usuario_v])
    db.commit()

    try:
        yield {
            "db": db,
            "u": usuario_u,
            "v": usuario_v,
            "mails": mails,
            "despachos": despachos,
            "reloj": reloj,
        }
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def test_ce1_solicitar_cambio_email_valido(entorno):
    """CE.1: pedido válido deja email sin cambiar, crea 1 fila y manda 1 mail con link."""
    db, u = entorno["db"], entorno["u"]
    res = solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="ClaveVieja123"),
    )
    assert res == {
        "confirmacion": (
            "Se mandó un mail a nuevo@prueba.com. "
            "Tocá el link para terminar el cambio."
        ),
        "requiere_verificacion_email": False,
    }
    db.refresh(u)
    assert u.email == "ana@prueba.com"

    filas = db.execute(
        select(CodigoVerificacion).where(CodigoVerificacion.tipo == TIPO_CAMBIO_EMAIL)
    ).scalars().all()
    assert len(filas) == 1
    assert filas[0].identificador == f"{u.id}|nuevo@prueba.com"
    assert filas[0].consumido is False
    assert _utc(filas[0].expiracion) == _BASE_UTC + timedelta(minutes=60)

    assert len(entorno["mails"]) == 1
    dest, asunto, cuerpo = entorno["mails"][0]
    assert dest == "nuevo@prueba.com"
    assert asunto == "Confirmá tu nuevo email en Argentum"
    assert "/usuarios/email/confirmar-cambio?" in cuerpo
    assert f"u={u.id}" in cuerpo
    assert "token=tok_fijo_1" in cuerpo

    notifs = db.execute(select(Notificacion)).scalars().all()
    assert len(notifs) == 0


def test_ce2_solicitar_email_de_otra_cuenta_no_revela(entorno):
    """CE.2: email de otra cuenta devuelve misma respuesta, 0 filas y avisa al titular."""
    db, u, v = entorno["db"], entorno["u"], entorno["v"]
    res = solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="OTRA@prueba.com", password_actual="ClaveVieja123"),
    )
    assert res == {
        "confirmacion": (
            "Se mandó un mail a otra@prueba.com. "
            "Tocá el link para terminar el cambio."
        ),
        "requiere_verificacion_email": False,
    }
    filas = db.execute(select(CodigoVerificacion)).scalars().all()
    assert len(filas) == 0

    assert len(entorno["mails"]) == 1
    dest, asunto, _ = entorno["mails"][0]
    assert dest == "otra@prueba.com"
    assert asunto == "Alguien quiso usar tu mail en Argentum"

    db.refresh(u)
    db.refresh(v)
    assert u.email == "ana@prueba.com"
    assert v.email == "otra@prueba.com"


def test_ce3_confirmar_cambio_ok_y_notificacion(entorno):
    """CE.3: confirmar aplica email, marca verificado, consume fila y notifica."""
    db, u = entorno["db"], entorno["u"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="ClaveVieja123"),
    )
    resultado = confirmar_cambio_email(db, str(u.id), "tok_fijo_1")
    assert resultado == "ok"

    db.refresh(u)
    assert u.email == "nuevo@prueba.com"
    assert u.email_verificado is True

    fila = db.execute(select(CodigoVerificacion)).scalar_one()
    assert fila.consumido is True

    notifs = db.execute(
        select(Notificacion).where(Notificacion.tipo == TipoNotificacion.CAMBIO_EMAIL)
    ).scalars().all()
    assert len(notifs) == 1
    assert notifs[0].datos_template == {"email": "nuevo@prueba.com"}
    assert entorno["despachos"] == [notifs[0].id]


def test_ce4_token_incorrecto_no_consume(entorno):
    """CE.4: token incorrecto devuelve vencido sin cambiar usuario ni consumir fila."""
    db, u = entorno["db"], entorno["u"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="ClaveVieja123"),
    )
    assert confirmar_cambio_email(db, str(u.id), "otro") == "vencido"

    db.refresh(u)
    assert u.email == "ana@prueba.com"
    fila = db.execute(select(CodigoVerificacion)).scalar_one()
    assert fila.consumido is False


def test_ce5_token_vencido_pasados_60_min(entorno):
    """CE.5: pasado el vencimiento (16:01) devuelve vencido."""
    db, u = entorno["db"], entorno["u"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="ClaveVieja123"),
    )
    entorno["reloj"]["ahora"] = _BASE_UTC + timedelta(minutes=61)
    assert confirmar_cambio_email(db, str(u.id), "tok_fijo_1") == "vencido"


def test_ce6_token_no_se_reutiliza(entorno):
    """CE.6: usar dos veces el mismo token devuelve vencido en la segunda."""
    db, u = entorno["db"], entorno["u"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="ClaveVieja123"),
    )
    assert confirmar_cambio_email(db, str(u.id), "tok_fijo_1") == "ok"
    assert confirmar_cambio_email(db, str(u.id), "tok_fijo_1") == "vencido"


def test_ce7_nuevo_pedido_invalida_el_anterior(entorno):
    """CE.7: segundo pedido invalida el token previo y deja vigente el nuevo."""
    db, u = entorno["db"], entorno["u"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="a@prueba.com", password_actual="ClaveVieja123"),
    )
    entorno["reloj"]["ahora"] = _BASE_UTC + timedelta(minutes=2)
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="b@prueba.com", password_actual="ClaveVieja123"),
    )
    assert confirmar_cambio_email(db, str(u.id), "tok_fijo_1") == "vencido"
    assert confirmar_cambio_email(db, str(u.id), "tok_fijo_2") == "ok"
    db.refresh(u)
    assert u.email == "b@prueba.com"


def test_ce8_espera_de_60_segundos(entorno):
    """CE.8: segundo pedido antes del minuto da 429; pasado el minuto se permite."""
    db, u = entorno["db"], entorno["u"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="a@prueba.com", password_actual="ClaveVieja123"),
    )
    entorno["reloj"]["ahora"] = _BASE_UTC + timedelta(seconds=30)
    with pytest.raises(HTTPException) as exc_info:
        solicitar_cambio_email(
            db,
            u,
            EditarEmail(email_nuevo="b@prueba.com", password_actual="ClaveVieja123"),
        )
    assert exc_info.value.status_code == 429
    assert (
        exc_info.value.detail
        == "Ya se mandó un mail recién. Esperá un minuto y probá de nuevo."
    )

    entorno["reloj"]["ahora"] = _BASE_UTC + timedelta(seconds=61)
    res = solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="b@prueba.com", password_actual="ClaveVieja123"),
    )
    assert res["requiere_verificacion_email"] is False


def test_ce9_email_tomado_antes_de_confirmar(entorno):
    """CE.9: si otra cuenta toma el email antes de confirmar, devuelve no_disponible."""
    db, u, v = entorno["db"], entorno["u"], entorno["v"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="ClaveVieja123"),
    )
    v.email = "nuevo@prueba.com"
    db.commit()

    assert confirmar_cambio_email(db, str(u.id), "tok_fijo_1") == "no_disponible"
    db.refresh(u)
    assert u.email == "ana@prueba.com"
    fila = db.execute(select(CodigoVerificacion)).scalar_one()
    assert fila.consumido is True


def test_ce10_validaciones_basicas(entorno):
    """CE.10: Google, contraseña mala, email igual e inválido dan 400 exactos."""
    db, u = entorno["db"], entorno["u"]

    with pytest.raises(HTTPException) as exc_pwd:
        solicitar_cambio_email(
            db,
            u,
            EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="Mala1234"),
        )
    assert exc_pwd.value.status_code == 400
    assert exc_pwd.value.detail == "La contraseña actual no es correcta."

    with pytest.raises(HTTPException) as exc_eq:
        solicitar_cambio_email(
            db,
            u,
            EditarEmail(email_nuevo="ana@prueba.com", password_actual="ClaveVieja123"),
        )
    assert exc_eq.value.status_code == 400
    assert exc_eq.value.detail == "El email ingresado es igual a tu email actual."

    with pytest.raises(HTTPException) as exc_inv:
        solicitar_cambio_email(
            db,
            u,
            EditarEmail.model_construct(
                email_nuevo="sinarroba",
                password_actual="ClaveVieja123",
            ),
        )
    assert exc_inv.value.status_code == 400
    assert exc_inv.value.detail == "Revisá el email."

    u_google = Usuario(
        id=uuid.uuid4(),
        nombre="G",
        apellido="User",
        email="g@prueba.com",
        email_verificado=True,
        auth_provider=AuthProvider.GOOGLE,
        moneda_principal=Moneda.ARS,
    )
    db.add(u_google)
    db.commit()
    with pytest.raises(HTTPException) as exc_g:
        solicitar_cambio_email(
            db,
            u_google,
            EditarEmail(email_nuevo="otro2@prueba.com", password_actual=None),
        )
    assert exc_g.value.status_code == 400
    assert (
        exc_g.value.detail
        == "Entrás con Google: el email se cambia en tu cuenta de Google."
    )


def test_ce11_endpoint_confirmar_cambio_redirige(entorno, monkeypatch):
    """CE.11: GET /usuarios/email/confirmar-cambio redirige con email_cambio."""
    db, u = entorno["db"], entorno["u"]
    solicitar_cambio_email(
        db,
        u,
        EditarEmail(email_nuevo="nuevo@prueba.com", password_actual="ClaveVieja123"),
    )

    storage_mem = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", storage_mem)
    monkeypatch.setattr(limiter._limiter, "storage", storage_mem)

    def _override_get_db():
        yield db

    fastapi_app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(fastapi_app)
        resp_ok = client.get(
            f"/usuarios/email/confirmar-cambio?u={u.id}&token=tok_fijo_1",
            follow_redirects=False,
        )
        assert resp_ok.status_code == 307
        assert (
            resp_ok.headers["location"]
            == f"{settings.FRONTEND_URL}/app/perfil?email_cambio=ok"
        )

        resp_malo = client.get(
            f"/usuarios/email/confirmar-cambio?u={u.id}&token=malo",
            follow_redirects=False,
        )
        assert resp_malo.status_code == 307
        assert (
            resp_malo.headers["location"]
            == f"{settings.FRONTEND_URL}/app/perfil?email_cambio=vencido"
        )

        resp_inv = client.get(
            "/usuarios/email/confirmar-cambio?u=abc&token=tok_fijo_1",
            follow_redirects=False,
        )
        assert resp_inv.status_code == 307
        assert (
            resp_inv.headers["location"]
            == f"{settings.FRONTEND_URL}/app/perfil?email_cambio=invalido"
        )
    finally:
        fastapi_app.dependency_overrides.pop(get_db, None)


def test_ce12_estatico_sin_texto_viejo_ni_session_local():
    """CE.12: sin el mensaje viejo en app/ y sin SessionLocal en cambio_email_service."""
    dir_app = _RAIZ_BACKEND / "app"
    apariciones = []
    for archivo in sorted(dir_app.rglob("*.py")):
        txt = archivo.read_text(encoding="utf-8")
        if "ya está siendo usado por otra cuenta" in txt:
            apariciones.append(str(archivo.relative_to(_RAIZ_BACKEND)))
    assert apariciones == [], f"Texto viejo encontrado en: {apariciones}"

    ruta_svc = dir_app / "services" / "cambio_email_service.py"
    assert "SessionLocal" not in ruta_svc.read_text(encoding="utf-8")
