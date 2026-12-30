# -*- coding: utf-8 -*-
"""Pruebas de API de S2: /cobros y POST /onboarding/ciclo-financiero."""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D
import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.core.reglas_texto_web import problemas_texto_web
from app.main import app
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria
from app.models.cobro_persona import CobroPersona
from app.models.patron_persona import PatronPersona
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import (
    AuthProvider,
    CicloAjusteDireccion,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Sexo,
    Usuario,
)
from app.services import dias_habiles_service
from scripts.seed_categorias import seed_categorias
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 2)


@pytest.fixture(autouse=True)
def _entorno_api(monkeypatch):
    had = hasattr(JSONB, "_compiler_dispatcher") and "sqlite" in getattr(
        JSONB._compiler_dispatcher, "specs", {}
    )
    if not had:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")
    orig = sa_types.Uuid.bind_processor

    def _safe(self, dialect):
        proc = orig(self, dialect)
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

    monkeypatch.setattr(sa_types.Uuid, "bind_processor", _safe)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    monkeypatch.setattr(limiter, "enabled", False)

    cache_ant = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2029):
        dias_habiles_service._feriados_cache[anio] = [f for f in FERIADOS if f.year == anio]
    fijar_hoy(monkeypatch, HOY)
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_ant)


@pytest.fixture
def db_api():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    seed_categorias(session)
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        engine.dispose()


@pytest.fixture
def api(db_api):
    estado: dict[str, Usuario] = {}

    def _override_db():
        yield db_api

    prev_db = app.dependency_overrides.get(get_db)
    prev_user = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: estado["user"]
    try:
        with TestClient(app) as client:
            yield client, estado, db_api
    finally:
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = prev_user


def _nuevo_usuario(db, email: str, onboarding_completo: bool = False) -> Usuario:
    u = Usuario(
        id=uuid.uuid4(),
        email=email,
        nombre="Lucía",
        apellido="Prueba",
        fecha_nacimiento=date(1994, 5, 10),
        sexo=Sexo.FEMENINO,
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        onboarding_completo=onboarding_completo,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _msg_error(resp) -> str:
    data = resp.json()
    if isinstance(data, dict) and "error" in data and isinstance(data["error"], dict):
        return data["error"]["message"]
    return str(data.get("detail", data))


# ------------------------------------------------------------------------------
# Alta (POST /onboarding/ciclo-financiero): 7 respuestas, pedido viejo y 422
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("nombre_caso", "payload", "esperado"),
    [
        (
            "una_vez_por_mes",
            {"cobros": [{"forma": "mes", "regla": "5"}], "mes": "cuando_cobro"},
            ("dia_fijo", "5", "cobro", 1, True),
        ),
        (
            "por_quincena",
            {
                "cobros": [{"forma": "quincena", "desde_dia": 5, "hasta_dia": 20}],
                "mes": "cuando_cobro",
            },
            ("dia_fijo", "5", "cobro", 1, True),
        ),
        (
            "por_semana",
            {"cobros": [{"forma": "semana", "dia_semana": 4}], "mes": "siempre"},
            ("dia_fijo", "1", "fijo", 1, False),
        ),
        (
            "por_dia_o_trabajo",
            {"cobros": [{"forma": "dia_o_trabajo"}], "mes": "siempre"},
            ("dia_fijo", "1", "fijo", 1, False),
        ),
        (
            "en_mas_de_un_lugar",
            {
                "cobros": [
                    {"nombre": "Trabajo 1", "forma": "mes", "regla": "5"},
                    {"nombre": "Trabajo 2", "forma": "mes", "regla": "12"},
                ],
                "mes": "el_que_mas_paga",
            },
            ("dia_fijo", "1", "cobro", 2, False),
        ),
        (
            "sin_fecha_fija",
            {"cobros": [{"forma": "sin_fecha"}], "mes": "siempre"},
            ("dia_fijo", "1", "fijo", 1, False),
        ),
        (
            "ahora_no_saltear",
            {"saltear": True, "cobros": [{"forma": "mes", "regla": "5"}]},
            ("dia_fijo", "1", "fijo", 0, False),
        ),
    ],
)
def test_alta_las_siete_respuestas(api, nombre_caso, payload, esperado):
    """Cada una de las siete respuestas del alta guarda ciclo, mes_modo y cobros exactos."""
    client, estado, db = api
    u = _nuevo_usuario(db, f"{nombre_caso}@test.com", onboarding_completo=False)
    estado["user"] = u

    resp = client.post("/onboarding/ciclo-financiero", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"completado": True, "siguiente_paso": "moneda"}

    db.refresh(u)
    ciclo_tipo_esp, ciclo_val_esp, mes_modo_esp, cant_cobros, hay_arranca = esperado
    assert u.ciclo_tipo == CicloTipo(ciclo_tipo_esp)
    assert u.ciclo_valor == ciclo_val_esp
    assert u.mes_modo == mes_modo_esp

    filas = db.execute(
        select(CobroPersona).where(CobroPersona.usuario_id == u.id)
    ).scalars().all()
    assert len(filas) == cant_cobros
    assert any(f.arranca_mes for f in filas) is hay_arranca


def test_alta_pedido_viejo_intacto_y_sin_tocar_tablas_nuevas(api):
    """El pedido del front viejo devuelve lo mismo y deja las dos tablas nuevas vacías."""
    client, estado, db = api
    u = _nuevo_usuario(db, "viejo@test.com", onboarding_completo=False)
    estado["user"] = u

    resp = client.post(
        "/onboarding/ciclo-financiero",
        json={
            "ciclo_tipo": "dia_fijo",
            "ciclo_valor": "10",
            "ciclo_ajuste_direccion": "anterior",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"completado": True, "siguiente_paso": "moneda"}

    db.refresh(u)
    assert u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert u.ciclo_valor == "10"
    assert u.ciclo_ajuste_direccion == CicloAjusteDireccion.ANTERIOR
    assert u.mes_modo == "fijo"
    assert db.execute(select(CobroPersona)).scalars().all() == []
    assert db.execute(select(PatronPersona)).scalars().all() == []


def test_alta_sin_ciclo_ni_cobros_sigue_siendo_422(api):
    """Un cuerpo vacío sin ciclo_tipo ni cobros ni saltear devuelve 422."""
    client, estado, db = api
    estado["user"] = _nuevo_usuario(db, "vacio@test.com", onboarding_completo=False)
    resp = client.post("/onboarding/ciclo-financiero", json={})
    assert resp.status_code == 422


def test_alta_con_cobros_y_despues_saltear_borra_activos(api):
    """Guardar cobros en el alta y luego tocar 'Ahora no' borra activos y deja ciclo día 1."""
    client, estado, db = api
    u = _nuevo_usuario(db, "saltear_despues@test.com", onboarding_completo=False)
    estado["user"] = u

    r1 = client.post(
        "/onboarding/ciclo-financiero",
        json={"cobros": [{"forma": "mes", "regla": "5"}], "mes": "cuando_cobro"},
    )
    assert r1.status_code == 200, r1.text
    db.refresh(u)
    assert u.mes_modo == "cobro"
    assert u.ciclo_valor == "5"
    assert (
        len(
            db.execute(
                select(CobroPersona).where(
                    CobroPersona.usuario_id == u.id, CobroPersona.estado == "activo"
                )
            )
            .scalars()
            .all()
        )
        == 1
    )

    r2 = client.post("/onboarding/ciclo-financiero", json={"saltear": True})
    assert r2.status_code == 200, r2.text
    db.refresh(u)
    assert u.mes_modo == "fijo"
    assert u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert u.ciclo_valor == "1"
    activos = (
        db.execute(
            select(CobroPersona).where(
                CobroPersona.usuario_id == u.id, CobroPersona.estado == "activo"
            )
        )
        .scalars()
        .all()
    )
    assert activos == []


# ------------------------------------------------------------------------------
# Errores exactos, aislamiento entre personas y cero montos fuera de monto_texto
# ------------------------------------------------------------------------------


def test_errores_exactos_y_reglas_web(api):
    """Cada error de /cobros devuelve su código, texto exacto y 0 problemas_texto_web."""
    client, estado, db = api
    u = _nuevo_usuario(db, "errores@test.com", onboarding_completo=True)
    estado["user"] = u

    casos_put = [
        (
            {"cobros": [{"forma": "mes", "desde_dia": 1}], "mes": "siempre"},
            400,
            "Elegí desde qué día y hasta qué día.",
        ),
        (
            {"cobros": [{"forma": "mes", "regla": "35"}], "mes": "siempre"},
            400,
            "El día tiene que ser del 1 al 31.",
        ),
        (
            {"cobros": [{"forma": "mes", "desde_dia": 0, "hasta_dia": 10}], "mes": "siempre"},
            400,
            "El día tiene que ser del 1 al 31.",
        ),
        (
            {"cobros": [{"forma": "mes", "regla": "cualquiera"}], "mes": "siempre"},
            400,
            "Elegí qué día cobrás.",
        ),
        (
            {
                "cobros": [{"forma": "mes", "regla": "5", "desde_dia": 1, "hasta_dia": 10}],
                "mes": "siempre",
            },
            400,
            "Elegí qué día cobrás.",
        ),
        (
            {"cobros": [{"forma": "semana", "dia_semana": 9}], "mes": "siempre"},
            400,
            "Elegí qué día cobrás.",
        ),
        (
            {
                "cobros": [
                    {"forma": "mes", "regla": "5"},
                    {"forma": "mes", "regla": "12"},
                ],
                "mes": "cuando_cobro",
            },
            400,
            "Elegí con qué cobro arranca tu mes.",
        ),
        (
            {"cobros": [{"forma": "semana", "dia_semana": 4}], "mes": "cuando_cobro"},
            400,
            "Con ese cobro no puede arrancar tu mes. Elegí otro.",
        ),
    ]
    for payload, codigo, esperado in casos_put:
        r = client.put("/cobros/forma", json=payload)
        assert r.status_code == codigo, r.text
        msg = _msg_error(r)
        assert msg == esperado
        assert problemas_texto_web(msg) == []

    # Cargar uno en ARS y uno en USD para probar juntar y separar
    r_ok = client.put(
        "/cobros/forma",
        json={
            "cobros": [
                {"nombre": "Pesos", "forma": "mes", "regla": "5", "moneda": "ARS"},
                {"nombre": "Dólares", "forma": "mes", "regla": "10", "moneda": "USD"},
            ],
            "mes": "siempre",
        },
    )
    assert r_ok.status_code == 200
    c_ars = r_ok.json()["cobros"][0]["id"]
    c_usd = r_ok.json()["cobros"][1]["id"]

    r_uno = client.post("/cobros/juntar", json={"ids": [c_ars]})
    assert r_uno.status_code == 400
    assert _msg_error(r_uno) == "Elegí dos cobros para juntar."
    assert problemas_texto_web(_msg_error(r_uno)) == []

    r_mon = client.post("/cobros/juntar", json={"ids": [c_ars, c_usd]})
    assert r_mon.status_code == 400
    assert _msg_error(r_mon) == "Solo se pueden juntar cobros en la misma moneda."
    assert problemas_texto_web(_msg_error(r_mon)) == []

    r_sep = client.post(f"/cobros/{c_ars}/separar")
    assert r_sep.status_code == 400
    assert _msg_error(r_sep) == "Ese cobro no está junto con otro."
    assert problemas_texto_web(_msg_error(r_sep)) == []

    r_404 = client.patch(f"/cobros/{uuid.uuid4()}", json={"nombre": "Otro"})
    assert r_404.status_code == 404
    assert _msg_error(r_404) == "Ese cobro ya no existe."
    assert problemas_texto_web(_msg_error(r_404)) == []


def test_otra_persona_recibe_404_en_patch_juntar_y_separar(api):
    """Ninguna persona puede modificar, juntar ni separar cobros de otra."""
    client, estado, db = api
    u1 = _nuevo_usuario(db, "dueno@test.com", onboarding_completo=True)
    u2 = _nuevo_usuario(db, "ajeno@test.com", onboarding_completo=True)

    estado["user"] = u1
    r1 = client.put(
        "/cobros/forma",
        json={
            "cobros": [
                {"nombre": "A", "forma": "mes", "regla": "5"},
                {"nombre": "B", "forma": "mes", "regla": "12"},
            ],
            "mes": "siempre",
        },
    )
    id1 = r1.json()["cobros"][0]["id"]
    id2 = r1.json()["cobros"][1]["id"]
    client.post("/cobros/juntar", json={"ids": [id1, id2]})

    estado["user"] = u2
    r_patch = client.patch(f"/cobros/{id1}", json={"nombre": "Hack"})
    assert r_patch.status_code == 404
    assert _msg_error(r_patch) == "Ese cobro ya no existe."

    r_juntar = client.post("/cobros/juntar", json={"ids": [id1, id2]})
    assert r_juntar.status_code == 404
    assert _msg_error(r_juntar) == "Ese cobro ya no existe."

    r_sep = client.post(f"/cobros/{id1}/separar")
    assert r_sep.status_code == 404
    assert _msg_error(r_sep) == "Ese cobro ya no existe."


def test_get_cobros_sin_montos_fuera_de_monto_texto(api):
    """GET /cobros no expone piso, típico, techo ni ningún monto fuera de monto_texto."""
    client, estado, db = api
    u = _nuevo_usuario(db, "montos@test.com", onboarding_completo=True)
    cta = Billetera(
        id=uuid.uuid4(),
        usuario_id=u.id,
        nombre="Banco",
        moneda=Moneda.ARS,
        saldo_inicial=D("0"),
        saldo_actual=D("0"),
        estado=EstadoBilletera.ACTIVA,
    )
    db.add(cta)
    db.flush()
    cat = db.query(Categoria).filter(Categoria.nombre == "Trabajo").one()
    sub = db.query(Subcategoria).filter(
        Subcategoria.categoria_id == cat.id, Subcategoria.nombre == "Sueldo"
    ).one()
    for mes in range(7, 12):
        db.add(
            Transaccion(
                id=uuid.uuid4(),
                usuario_id=u.id,
                billetera_id=cta.id,
                tipo=TipoTransaccion.INGRESO,
                monto=D("1000000"),
                moneda=Moneda.ARS,
                fecha=date(2026, mes, 5),
                descripcion="Sueldo",
                categoria_id=cat.id,
                subcategoria_id=sub.id,
                metodo_pago=MetodoPago.TRANSFERENCIA,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            )
        )
    db.commit()

    estado["user"] = u
    resp = client.get("/cobros")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["cobros"]) == 1
    cobro = body["cobros"][0]
    assert cobro["monto_texto"] == "Suele ser unos $1.000.000."
    for clave_prohibida in ("piso", "tipico", "techo", "monto"):
        assert clave_prohibida not in cobro
    assert set(body.keys()) == {
        "mes_modo",
        "mes_texto",
        "aviso_deja_de_arrancar",
        "dia_siempre",
        "cobros",
        "terminados",
        "opciones",
    }
    assert set(body["opciones"].keys()) == {
        "formas",
        "dias_habiles",
        "dias_semana",
        "ajustes",
        "mes",
    }
