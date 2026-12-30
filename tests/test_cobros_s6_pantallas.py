# -*- coding: utf-8 -*-
"""Pruebas de sueldos_s6 backend 3 de 3: datos para pantallas de cobros, fin de mes, comparativa y admin."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal as D
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.auth import get_current_admin_user, get_current_user
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.core.reglas_texto_web import problemas_texto_web
from app.main import app
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cobro_persona import CobroPersona
from app.models.factura import Factura
from app.models.inicio_mes import InicioMes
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
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Sexo,
    Usuario,
)
from app.schemas.cobros import CobroDichoIn
from app.schemas.onboarding import CicloFinancieroRequest
from app.services import (
    analisis_comparativa_service,
    cobros_persona_service,
    dias_habiles_service,
    fin_de_mes_service,
    mes_persona_service,
    preguntas_cobro_service,
)
from app.services.fin_de_mes_textos import linea_saldo, mensaje_wpp, textos_tarjeta
from app.services.frescura_service import Frescura
from scripts.seed_categorias import seed_categorias
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy

HOY_DEFECTO = date(2026, 12, 15)
MILLON = D("1000000")


@pytest.fixture(autouse=True)
def _entorno_s6(monkeypatch):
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
        dias_habiles_service._feriados_cache[anio] = [
            f for f in FERIADOS if f.year == anio
        ]
    fijar_hoy(monkeypatch, HOY_DEFECTO)
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_ant)


@pytest.fixture
def db_s6():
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
def api(db_s6):
    estado: dict[str, Usuario] = {}

    def _override_db():
        yield db_s6

    prev = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: estado["user"]
    try:
        with TestClient(app) as client:
            yield client, estado, db_s6
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)


@pytest.fixture
def api_sin_sesion(db_s6):
    def _override_db():
        yield db_s6

    prev = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as client:
            yield client, db_s6
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)


@pytest.fixture
def api_admin(db_s6):
    estado: dict[str, Usuario] = {}

    def _override_db():
        yield db_s6

    prev = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_admin_user] = lambda: estado["admin"]
    try:
        with TestClient(app) as client:
            yield client, estado, db_s6
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)


def _nuevo_usuario(
    db,
    email: str,
    *,
    onboarding_completo: bool = True,
    ciclo_tipo: CicloTipo | None = CicloTipo.DIA_FIJO,
    ciclo_valor: str | None = "1",
    is_admin: bool = False,
) -> Usuario:
    u = Usuario(
        id=uuid.uuid4(),
        email=email,
        nombre="Sofía",
        apellido="Prueba",
        fecha_nacimiento=date(1993, 4, 12),
        sexo=Sexo.FEMENINO,
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.ADMIN if is_admin else RolUsuario.USUARIO,
        is_admin=is_admin,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=ciclo_tipo,
        ciclo_valor=ciclo_valor,
        onboarding_completo=onboarding_completo,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _crear_cuenta(
    db,
    usuario: Usuario,
    nombre: str = "Galicia",
    moneda: Moneda = Moneda.ARS,
    saldo: D = D("0"),
) -> Billetera:
    cta = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo,
        saldo_actual=saldo,
        estado=EstadoBilletera.ACTIVA,
    )
    db.add(cta)
    db.commit()
    db.refresh(cta)
    return cta


def _cat_sub(
    db,
    cat_nombre: str,
    sub_nombre: str | None = None,
    tipo: TipoCategoria = TipoCategoria.INGRESO,
):
    cat = (
        db.query(Categoria)
        .filter(Categoria.nombre == cat_nombre, Categoria.tipo == tipo)
        .one()
    )
    if sub_nombre is None:
        return cat.id, None
    sub = (
        db.query(Subcategoria)
        .filter(Subcategoria.categoria_id == cat.id, Subcategoria.nombre == sub_nombre)
        .one()
    )
    return cat.id, sub.id


def _agregar_tx(
    db,
    usuario: Usuario,
    cuenta: Billetera,
    tipo: TipoTransaccion,
    fecha: date,
    monto: D,
    cat_nombre: str,
    sub_nombre: str | None = None,
) -> Transaccion:
    tipo_cat = (
        TipoCategoria.INGRESO
        if tipo == TipoTransaccion.INGRESO
        else TipoCategoria.EGRESO
    )
    cat_id, sub_id = _cat_sub(db, cat_nombre, sub_nombre, tipo=tipo_cat)
    tx = Transaccion(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        billetera_id=cuenta.id,
        tipo=tipo,
        monto=monto,
        moneda=cuenta.moneda,
        fecha=fecha,
        descripcion=sub_nombre or cat_nombre,
        categoria_id=cat_id,
        subcategoria_id=sub_id,
        metodo_pago=(
            MetodoPago.TRANSFERENCIA
            if tipo == TipoTransaccion.INGRESO
            else MetodoPago.DEBITO
        ),
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    db.add(tx)
    return tx


def _msg_error(resp) -> str:
    data = resp.json()
    if isinstance(data, dict) and "error" in data and isinstance(data["error"], dict):
        return data["error"]["message"]
    return str(data.get("detail", data))


# ==============================================================================
# Punto 1: POST /cobros/vista-previa (sin escribir, sirve antes del alta)
# ==============================================================================


@pytest.mark.parametrize(
    ("hoy_caso", "payload", "texto_esperado"),
    [
        # Día 5 con ajuste anterior (5/12/2026 es sábado -> 4/12)
        (
            date(2026, 12, 15),
            {"cobros": [{"forma": "mes", "regla": "5", "ajuste": "anterior"}], "mes": "cuando_cobro"},
            "Tu mes iría del 4 de diciembre al próximo cobro.",
        ),
        # Día 5 sin ajuste
        (
            date(2026, 12, 15),
            {"cobros": [{"forma": "mes", "regla": "5"}], "mes": "cuando_cobro"},
            "Tu mes iría del 5 de diciembre al próximo cobro.",
        ),
        # Último día hábil (noviembre 2026 -> 30/11)
        (
            date(2026, 12, 15),
            {"cobros": [{"forma": "mes", "regla": "ultimo_dia_habil"}], "mes": "cuando_cobro"},
            "Tu mes iría del 30 de noviembre al próximo cobro.",
        ),
        # Rango que cruza de mes (28 al 3 -> medio 31 -> 30/11)
        (
            date(2026, 12, 15),
            {"cobros": [{"forma": "mes", "desde_dia": 28, "hasta_dia": 3}], "mes": "cuando_cobro"},
            "Tu mes iría del 30 de noviembre al próximo cobro.",
        ),
        # Quincena 5 y 20
        (
            date(2026, 12, 15),
            {"cobros": [{"forma": "quincena", "desde_dia": 5, "hasta_dia": 20}], "mes": "cuando_cobro"},
            "Tu mes iría del 5 de diciembre al próximo cobro.",
        ),
        # Dos trabajos: arranca el del 12 en dólares
        (
            date(2026, 12, 15),
            {
                "cobros": [
                    {"nombre": "A", "forma": "mes", "regla": "5", "moneda": "ARS"},
                    {"nombre": "B", "forma": "mes", "regla": "12", "moneda": "USD", "arranca_mes": True},
                ],
                "mes": "cuando_cobro",
            },
            "Tu mes iría del 12 de diciembre al próximo cobro.",
        ),
        # Siempre sin ciclo_* -> del 1 al 31 de diciembre
        (
            date(2026, 12, 15),
            {"cobros": [{"forma": "semana", "dia_semana": 4}], "mes": "siempre"},
            "Tu mes iría del 1 al 31 de diciembre.",
        ),
        # mes null sin ciclo_* -> del 1 al 31 de diciembre
        (
            date(2026, 12, 15),
            {"cobros": [], "mes": None},
            "Tu mes iría del 1 al 31 de diciembre.",
        ),
        # Siempre con día 5 -> cruza de mes
        (
            date(2026, 12, 15),
            {"cobros": [], "mes": "siempre", "ciclo_tipo": "dia_fijo", "ciclo_valor": "5"},
            "Tu mes iría del 5 de diciembre al 4 de enero.",
        ),
        # Siempre con último día hábil -> 30/11 al 30/12
        (
            date(2026, 12, 15),
            {"cobros": [], "mes": "siempre", "ciclo_tipo": "regla", "ciclo_valor": "ultimo_dia_habil"},
            "Tu mes iría del 30 de noviembre al 30 de diciembre.",
        ),
        # Hoy = último día del mes (31/12)
        (
            date(2026, 12, 31),
            {"cobros": [], "mes": "siempre"},
            "Tu mes iría del 1 al 31 de diciembre.",
        ),
        # Febrero (28 días)
        (
            date(2026, 2, 15),
            {"cobros": [], "mes": "siempre"},
            "Tu mes iría del 1 al 28 de febrero.",
        ),
        # Febrero con día 31 (cae en 31 ene a 27 feb)
        (
            date(2026, 2, 15),
            {"cobros": [], "mes": "siempre", "ciclo_tipo": "dia_fijo", "ciclo_valor": "31"},
            "Tu mes iría del 31 de enero al 27 de febrero.",
        ),
        # El que más paga
        (
            date(2026, 12, 15),
            {"cobros": [{"forma": "mes", "regla": "5"}, {"forma": "mes", "regla": "12"}], "mes": "el_que_mas_paga"},
            "Tu mes va a arrancar con el cobro que más te pague, cuando haya dos meses anotados.",
        ),
    ],
)
def test_vista_previa_casos_y_no_escribe_nada(
    api, monkeypatch, hoy_caso, payload, texto_esperado
):
    """POST /cobros/vista-previa funciona antes del alta, no escribe nada y arma los textos exactos."""
    client, estado, db = api
    fijar_hoy(monkeypatch, hoy_caso)
    u = _nuevo_usuario(
        db,
        f"vp_{uuid.uuid4().hex[:8]}@test.com",
        onboarding_completo=False,
        ciclo_tipo=None,
        ciclo_valor=None,
    )
    estado["user"] = u

    resp = client.post("/cobros/vista-previa", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"texto": texto_esperado}

    assert db.execute(select(CobroPersona)).scalars().all() == []
    assert db.execute(select(InicioMes)).scalars().all() == []
    assert db.execute(select(PatronPersona)).scalars().all() == []
    assert not db.dirty and not db.new and not db.deleted


def test_vista_previa_errores_como_guardar_forma_y_comparte_eleccion_con_onboarding(api):
    """Los errores 400 coinciden con guardar_forma y la elección coincide con onboarding."""
    client, estado, db = api
    estado["user"] = _nuevo_usuario(
        db, "vp_err@test.com", onboarding_completo=False, ciclo_tipo=None, ciclo_valor=None
    )

    casos_error = [
        (
            {"cobros": [{"forma": "semana", "dia_semana": 4}], "mes": "cuando_cobro"},
            "Con ese cobro no puede arrancar tu mes. Elegí otro.",
        ),
        (
            {
                "cobros": [{"forma": "mes", "regla": "5"}, {"forma": "mes", "regla": "12"}],
                "mes": "cuando_cobro",
            },
            "Elegí con qué cobro arranca tu mes.",
        ),
        (
            {"cobros": [{"forma": "mes", "regla": "35"}], "mes": "siempre"},
            "El día tiene que ser del 1 al 31.",
        ),
        (
            {"cobros": [{"forma": "mes", "desde_dia": 4}], "mes": "siempre"},
            "Elegí desde qué día y hasta qué día.",
        ),
    ]
    for payload, esperado in casos_error:
        r = client.post("/cobros/vista-previa", json=payload)
        assert r.status_code == 400, r.text
        msg = _msg_error(r)
        assert msg == esperado
        assert problemas_texto_web(msg) == []

    # Paridad con el esquema del alta
    req_alta = CicloFinancieroRequest.model_validate(
        {
            "cobros": [
                {"forma": "mes", "regla": "5"},
                {"forma": "mes", "regla": "12", "arranca_mes": True},
            ],
            "mes": "cuando_cobro",
        }
    )
    assert req_alta.ciclo_tipo == CicloTipo.DIA_FIJO
    assert req_alta.ciclo_valor == "12"


# ==============================================================================
# Punto 2 y Punto 3: POST /cobros, aviso_deja_de_arrancar y puede_arrancar
# ==============================================================================


def test_post_cobro_suma_sin_tocar_demas_tope_10_y_commit_false(api):
    """POST /cobros agrega uno sin tocar los otros, valida arranca_mes, tope 10 y commit=False."""
    client, estado, db = api
    u = _nuevo_usuario(db, "post_cobro@test.com")
    estado["user"] = u

    # Primer cobro arranca el mes (día 5)
    r1 = client.post(
        "/cobros",
        json={"nombre": "Trabajo 1", "forma": "mes", "regla": "5", "arranca_mes": True},
    )
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["mes_modo"] == "cobro"
    assert b1["aviso_deja_de_arrancar"] == (
        "Con eso tu mes va a arrancar siempre el 1 de cada mes."
    )
    assert len(b1["cobros"]) == 1
    assert b1["cobros"][0]["arranca_mes"] is True

    # Validar opciones.formas[].puede_arrancar y null en el resto
    formas = {op["valor"]: op["puede_arrancar"] for op in b1["opciones"]["formas"]}
    assert formas == {
        "mes": True,
        "quincena": True,
        "semana": False,
        "cada_14": False,
        "dia_o_trabajo": False,
        "sin_fecha": False,
    }
    for lista_k in ("dias_habiles", "dias_semana", "ajustes", "mes"):
        assert all(op["puede_arrancar"] is None for op in b1["opciones"][lista_k])

    # Agregar segundo cobro en dólares (semanal, no arranca) sin tocar el primero
    r2 = client.post(
        "/cobros",
        json={
            "nombre": "Freelance USD",
            "forma": "semana",
            "dia_semana": 4,
            "moneda": "USD",
        },
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert len(b2["cobros"]) == 2
    assert any(c["nombre"] == "Trabajo 1" and c["arranca_mes"] is True for c in b2["cobros"])
    assert any(
        c["nombre"] == "Freelance USD" and c["moneda"] == "USD" and c["arranca_mes"] is False
        for c in b2["cobros"]
    )

    # Intentar agregar semanal con arranca_mes=True -> 400
    r_bad = client.post(
        "/cobros",
        json={"forma": "semana", "dia_semana": 4, "arranca_mes": True},
    )
    assert r_bad.status_code == 400
    assert _msg_error(r_bad) == "Con ese cobro no puede arrancar tu mes. Elegí otro."

    # Agregar uno con arranca_mes=True (quincena) reemplaza al que arranca sin borrar nada
    r3 = client.post(
        "/cobros",
        json={
            "nombre": "Trabajo 2",
            "forma": "quincena",
            "desde_dia": 5,
            "hasta_dia": 20,
            "arranca_mes": True,
        },
    )
    assert r3.status_code == 200, r3.text
    b3 = r3.json()
    assert len(b3["cobros"]) == 3
    arrancan = [c["nombre"] for c in b3["cobros"] if c["arranca_mes"]]
    assert arrancan == ["Trabajo 2"]

    # Completar hasta 10 activos dichos y comprobar el tope en el 11.º
    for idx in range(4, 11):
        rx = client.post(
            "/cobros",
            json={"nombre": f"Extra {idx}", "forma": "mes", "regla": str(idx)},
        )
        assert rx.status_code == 200, rx.text
    assert len(rx.json()["cobros"]) == 10

    r11 = client.post(
        "/cobros",
        json={"nombre": "Onceavo", "forma": "mes", "regla": "25"},
    )
    assert r11.status_code == 400
    msg11 = _msg_error(r11)
    assert msg11 == "Ya tenés 10 cobros. Sacá uno para agregar otro."
    assert problemas_texto_web(msg11) == []

    # commit=False no hace commit
    u_atom = _nuevo_usuario(db, "post_atom@test.com")
    with patch.object(db, "commit", wraps=db.commit) as spy_commit:
        cobros_persona_service.agregar_cobro(
            db,
            u_atom,
            CobroDichoIn(nombre="Provisorio", forma="mes", regla="5"),
            hoy=HOY_DEFECTO,
            commit=False,
        )
        assert spy_commit.call_count == 0
        db.rollback()
    assert (
        db.execute(
            select(CobroPersona).where(CobroPersona.usuario_id == u_atom.id)
        )
        .scalars()
        .all()
        == []
    )


# ==============================================================================
# Punto 4: PUT /usuarios/me/ciclo-financiero con mes="siempre"
# ==============================================================================


def test_ciclo_financiero_mes_siempre_y_sin_mes(api, monkeypatch):
    """mes='siempre' pasa a fijo, limpia arranca_mes y llama a cambio_de_modo (también sin resolver)."""
    client, estado, db = api
    u = _nuevo_usuario(db, "ciclo_siempre@test.com")
    estado["user"] = u

    # 1. Con cobro activo que arranca el mes -> PUT con mes="siempre"
    r_add = client.post(
        "/cobros",
        json={"nombre": "Sueldo", "forma": "mes", "regla": "5", "arranca_mes": True},
    )
    assert r_add.status_code == 200
    db.refresh(u)
    assert u.mes_modo == "cobro"

    llamadas_cambio: list[tuple] = []
    real_cambio = mes_persona_service.cambio_de_modo

    def spy_cambio(*args, **kwargs):
        llamadas_cambio.append((args, kwargs))
        return real_cambio(*args, **kwargs)

    monkeypatch.setattr(mes_persona_service, "cambio_de_modo", spy_cambio)

    r_put = client.put(
        "/usuarios/me/ciclo-financiero",
        json={"ciclo_tipo": "dia_fijo", "ciclo_valor": "10", "mes": "siempre"},
    )
    assert r_put.status_code == 200, r_put.text
    body = r_put.json()
    assert body["mes_modo"] == "fijo"
    assert body["ciclo_valor"] == "10"
    assert len(llamadas_cambio) == 1
    assert llamadas_cambio[0][0][2] == "cobro"

    filas = db.execute(
        select(CobroPersona).where(CobroPersona.usuario_id == u.id)
    ).scalars().all()
    assert filas and not any(f.arranca_mes for f in filas)

    # 2. Con "el_que_mas_paga" sin resolver (mes_modo="cobro", ningún arranca_mes)
    llamadas_cambio.clear()
    r_eq = client.put(
        "/cobros/forma",
        json={
            "cobros": [
                {"nombre": "A", "forma": "mes", "regla": "5"},
                {"nombre": "B", "forma": "mes", "regla": "12"},
            ],
            "mes": "el_que_mas_paga",
        },
    )
    assert r_eq.status_code == 200
    db.refresh(u)
    assert u.mes_modo == "cobro"

    llamadas_cambio.clear()
    r_put2 = client.put(
        "/usuarios/me/ciclo-financiero",
        json={
            "ciclo_tipo": "regla",
            "ciclo_valor": "ultimo_dia_habil",
            "mes": "siempre",
        },
    )
    assert r_put2.status_code == 200, r_put2.text
    assert r_put2.json()["mes_modo"] == "fijo"
    assert r_put2.json()["ciclo_valor"] == "ultimo_dia_habil"
    assert len(llamadas_cambio) == 1
    assert llamadas_cambio[0][0][2] == "cobro"

    # 3. Sin `mes` mantiene mes_modo="cobro" y arranca_mes tal como estaban
    r_c = client.put(
        "/cobros/forma",
        json={"cobros": [{"forma": "mes", "regla": "5"}], "mes": "cuando_cobro"},
    )
    assert r_c.status_code == 200
    r_sin = client.put(
        "/usuarios/me/ciclo-financiero",
        json={"ciclo_tipo": "dia_fijo", "ciclo_valor": "7"},
    )
    assert r_sin.status_code == 200
    assert r_sin.json()["mes_modo"] == "cobro"
    assert r_sin.json()["ciclo_valor"] == "7"


# ==============================================================================
# Punto 5: RespuestaPreguntaOut.terminado y deshacer con PATCH {estado:"activo"}
# ==============================================================================


def test_ya_no_devuelve_terminado_y_patch_activo_deja_lista_igual(api, monkeypatch):
    """Con el id `terminado` de 'ya_no', PATCH {estado:'activo'} deja igual dicho, aprendido y grupo."""
    client, estado, db = api

    # Caso A: cobro dicho
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    u_dicho = _nuevo_usuario(db, "deshacer_dicho@test.com")
    cta_d = _crear_cuenta(db, u_dicho)
    for m in (7, 8, 9, 10, 11):
        _agregar_tx(db, u_dicho, cta_d, TipoTransaccion.INGRESO, date(2026, m, 5), MILLON, "Trabajo", "Sueldo")
    db.commit()
    estado["user"] = u_dicho
    client.put(
        "/cobros/forma",
        json={"cobros": [{"nombre": "Sueldo", "forma": "mes", "regla": "5"}], "mes": "siempre"},
    )

    fijar_hoy(monkeypatch, date(2026, 12, 10))
    antes_d = client.get("/cobros").json()
    preg_d = client.get("/cobros/pregunta").json()
    assert preg_d is not None
    resp_d = client.post(
        f"/cobros/pregunta/{preg_d['id']}", json={"respuesta": "ya_no"}
    ).json()
    assert resp_d["terminado"] == antes_d["cobros"][0]["id"]
    despues_d = client.patch(
        f"/cobros/{resp_d['terminado']}", json={"estado": "activo"}
    ).json()
    assert despues_d == antes_d

    # Caso B: cobro aprendido
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    u_ap = _nuevo_usuario(db, "deshacer_ap@test.com")
    cta_a = _crear_cuenta(db, u_ap)
    for m in (7, 8, 9, 10, 11):
        _agregar_tx(db, u_ap, cta_a, TipoTransaccion.INGRESO, date(2026, m, 5), MILLON, "Trabajo", "Sueldo")
    db.commit()
    estado["user"] = u_ap

    fijar_hoy(monkeypatch, date(2026, 12, 10))
    antes_a = client.get("/cobros").json()
    assert antes_a["cobros"][0]["origen"] == "app"
    preg_a = client.get("/cobros/pregunta").json()
    assert preg_a is not None
    resp_a = client.post(
        f"/cobros/pregunta/{preg_a['id']}", json={"respuesta": "ya_no"}
    ).json()
    assert resp_a["terminado"] == antes_a["cobros"][0]["id"]
    despues_a = client.patch(
        f"/cobros/{resp_a['terminado']}", json={"estado": "activo"}
    ).json()
    assert despues_a == antes_a

    # Caso C: grupo con dos partes
    fijar_hoy(monkeypatch, date(2026, 11, 25))
    u_g = _nuevo_usuario(db, "deshacer_grupo@test.com")
    cta_g = _crear_cuenta(db, u_g)
    for m in (7, 8, 9, 10, 11):
        _agregar_tx(db, u_g, cta_g, TipoTransaccion.INGRESO, date(2026, m, 5), D("600000"), "Trabajo", "Sueldo")
        _agregar_tx(db, u_g, cta_g, TipoTransaccion.INGRESO, date(2026, m, 10), D("400000"), "Trabajo", "Bonos y extras")
    db.commit()
    estado["user"] = u_g
    lista_g = client.get("/cobros").json()
    ids_g = [c["id"] for c in lista_g["cobros"]]
    client.post("/cobros/juntar", json={"ids": ids_g})

    fijar_hoy(monkeypatch, date(2026, 12, 12))
    antes_g = client.get("/cobros").json()
    assert len(antes_g["cobros"]) == 1 and len(antes_g["cobros"][0]["partes"]) == 1
    preg_g = client.get("/cobros/pregunta").json()
    assert preg_g is not None
    resp_g = client.post(
        f"/cobros/pregunta/{preg_g['id']}", json={"respuesta": "ya_no"}
    ).json()
    assert resp_g["terminado"] == antes_g["cobros"][0]["id"]
    despues_g = client.patch(
        f"/cobros/{resp_g['terminado']}", json={"estado": "activo"}
    ).json()
    assert despues_g == antes_g


def test_patch_activo_deshace_perfil_y_devuelve_arranca_mes(api):
    """Deshacer 'terminado' y 'no_es_fijo' desde Perfil devuelve el cobro como el que arranca el mes."""
    client, estado, db = api
    u = _nuevo_usuario(db, "deshacer_perfil@test.com")
    estado["user"] = u

    r_ini = client.put(
        "/cobros/forma",
        json={
            "cobros": [
                {"nombre": "Sueldo", "forma": "mes", "regla": "5", "arranca_mes": True},
                {"nombre": "Extra", "forma": "mes", "regla": "15"},
            ],
            "mes": "cuando_cobro",
        },
    ).json()
    sueldo_id = next(c["id"] for c in r_ini["cobros"] if c["nombre"] == "Sueldo")

    for estado_baja in ("terminado", "no_es_fijo"):
        r_baja = client.patch(f"/cobros/{sueldo_id}", json={"estado": estado_baja}).json()
        assert r_baja["mes_texto"] == "Elegí con qué cobro arranca tu mes."
        assert any(c["id"] == sueldo_id and c["estado"] == estado_baja for c in r_baja["terminados"])

        r_undo = client.patch(f"/cobros/{sueldo_id}", json={"estado": "activo"}).json()
        assert r_undo["mes_modo"] == "cobro"
        assert r_undo["mes_texto"] == "Tu mes arranca cuando cobrás."
        assert r_undo["terminados"] == []
        sueldo_undo = next(c for c in r_undo["cobros"] if c["id"] == sueldo_id)
        assert sueldo_undo["estado"] == "activo"
        assert sueldo_undo["arranca_mes"] is True


# ==============================================================================
# Punto 6: Fin de mes (textos_tarjeta, linea_cobro, rango, esperando_cobro y "mes")
# ==============================================================================


def _res_fdm(**overrides):
    base = dict(
        estado="completo",
        hoy=date(2026, 12, 15),
        inicio_ciclo=date(2026, 12, 1),
        fin_ciclo=date(2026, 12, 31),
        proximo_ingreso=date(2027, 1, 10),
        cobra_en_ciclo=True,
        cobros_en_ciclo=1,
        cobro_atrasado=False,
        cobro_estimado=False,
        libre_ars=D("400000"),
        libre_hasta_cobro=D("450000"),
        ingreso_esperado=MILLON,
        ingreso_posible=MILLON,
        rango_bajo=D("800000"),
        rango_alto=D("900000"),
        rango=SimpleNamespace(
            gasto_restante_bajo=D("200000"),
            gasto_restante_alto=D("300000"),
        ),
        ciclos=4,
        veces=0,
        factor_cobertura=D("1"),
        total_compromisos_ars=D("50000"),
        gasto_cotidiano_actual=D("100000"),
        ritmo_diario_actual=D("10000"),
        ritmo_diario_habitual=D("12000"),
        dias_transcurridos=15,
        dias_totales=31,
        dias_restantes=16,
        proximo_cobro_rango=None,
        esperando_cobro=False,
        saldo_inicio=D("450000"),
        movimiento=D("-50000"),
        saldo_hoy=D("400000"),
        libre_usd=D("0"),
        frescura=Frescura(date(2026, 12, 14), 1, 7, 5, False),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_fin_de_mes_textos_tarjeta_linea_cobro_rango_esperando_y_mes():
    """Verifica todos los casos de linea_cobro, respaldo sin repetición, esperando y 'mes'."""
    # 1. Fecha fija positiva: viaja en linea_cobro y no se repite en respaldo
    tt_fijo = textos_tarjeta(_res_fdm())
    assert tt_fijo["linea_cobro"] == "Hasta tu próximo cobro (el 10/01) te quedan $450.000."
    respaldo_fijo = next(f for f in tt_fijo["filas"] if f["id"] == "respaldo")
    assert tt_fijo["linea_cobro"] not in respaldo_fijo["notas"]

    # 2. Rango dicho entre 4 y 10 (positivo y negativo)
    tt_rango = textos_tarjeta(_res_fdm(proximo_cobro_rango=(4, 10)))
    assert (
        tt_rango["linea_cobro"]
        == "Hasta tu próximo cobro (entre el 4 y el 10) te quedan $450.000."
    )
    tt_neg = textos_tarjeta(
        _res_fdm(libre_hasta_cobro=D("-35000"), proximo_cobro_rango=(4, 10))
    )
    assert (
        tt_neg["linea_cobro"]
        == "Hasta tu próximo cobro (entre el 4 y el 10) te faltan $35.000."
    )
    tt_neg_fijo = textos_tarjeta(_res_fdm(libre_hasta_cobro=D("-35000")))
    assert tt_neg_fijo["linea_cobro"] == "Hasta tu próximo cobro (el 10/01) te faltan $35.000."

    # 3. Igual al libre de hoy -> null; sin fecha -> null; atrasado -> null
    assert textos_tarjeta(_res_fdm(libre_hasta_cobro=D("400000")))["linea_cobro"] is None
    assert textos_tarjeta(_res_fdm(proximo_ingreso=None))["linea_cobro"] is None
    assert textos_tarjeta(_res_fdm(cobro_atrasado=True))["linea_cobro"] is None

    # 4. Fuera del mes con rango dicho -> nota en respaldo
    tt_fuera = textos_tarjeta(
        _res_fdm(
            cobra_en_ciclo=False,
            libre_hasta_cobro=None,
            proximo_cobro_rango=(4, 10),
        )
    )
    assert tt_fuera["subtitulo"] == "Es con lo que llegarías al 31/12, cuando termina tu mes."
    respaldo_fuera = next(f for f in tt_fuera["filas"] if f["id"] == "respaldo")
    assert "Tu próximo cobro suele llegar entre el 4 y el 10." in respaldo_fuera["notas"]

    # 5. Esperando cobro -> progreso_ciclo.etiqueta_der
    tt_esp = textos_tarjeta(_res_fdm(esperando_cobro=True))
    assert tt_esp["progreso_ciclo"]["etiqueta_der"] == "Esperando tu cobro"

    # 6. Último día del mes + sin gastos + sin ritmo habitual -> "mes", nunca "ciclo"
    tt_ult = textos_tarjeta(
        _res_fdm(
            hoy=date(2026, 12, 31),
            dias_transcurridos=31,
            dias_restantes=0,
            ritmo_diario_actual=D("0"),
            gasto_cotidiano_actual=D("0"),
        )
    )
    assert tt_ult["progreso_ciclo"]["etiqueta_der"] == "Último día de tu mes"
    assert (
        "Como hoy termina tu mes, ya no resta gastos estimados."
        in tt_ult["filas"][0]["notas"]
    )
    assert tt_ult["filas"][1]["texto"] == "Todavía no registraste gastos cotidianos este mes."

    tt_sin_ritmo = textos_tarjeta(
        _res_fdm(ritmo_diario_habitual=None, gasto_cotidiano_actual=D("75000"))
    )
    assert tt_sin_ritmo["filas"][1]["texto"] == "Llevás $75.000 en gastos cotidianos este mes."

    # 7. mensaje_wpp y linea_saldo intactos
    r_wpp = _res_fdm(proximo_ingreso=date(2026, 12, 25))
    assert "Hasta tu cobro del 25/12 te quedan $450.000 libres." in mensaje_wpp(r_wpp)
    assert linea_saldo(r_wpp) == "-$50.000 en el ciclo (empezaste con $450.000)."


def test_fin_de_mes_integracion_rango_y_esperando_cobro(api, monkeypatch):
    """Integración real: cobro entre el 4 y el 10 (linea_cobro) y esperando_cobro por /dashboard/fin-de-mes."""
    client, estado, db = api
    u = _nuevo_usuario(db, "fdm_s6@test.com", ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor="1")
    cta = _crear_cuenta(db, u, saldo=D("500000"))
    for m in (8, 9, 10, 11):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, m, 6), MILLON, "Trabajo", "Sueldo")
        _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, date(2026, m, 15), D("300000"), "Alimentación", "Supermercado")
    _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, date(2026, 12, 1), D("10000"), "Alimentación", "Supermercado")
    cat_hog, _ = _cat_sub(db, "Vivienda", tipo=TipoCategoria.EGRESO)
    db.add(
        Factura(
            usuario_id=u.id,
            descripcion="Luz",
            monto=D("50000"),
            moneda=Moneda.ARS,
            fecha_vencimiento=date(2026, 12, 20),
            categoria_id=cat_hog,
            estado="pendiente",
            origen="whatsapp_pdf",
        )
    )
    db.commit()

    fijar_hoy(monkeypatch, date(2026, 12, 2))
    frescura_ok = Frescura(date(2026, 12, 1), 1, 7, 5, False)
    monkeypatch.setattr(fin_de_mes_service, "calcular_frescura", lambda *a, **k: frescura_ok)
    estado["user"] = u
    client.put(
        "/cobros/forma",
        json={
            "cobros": [{"forma": "mes", "desde_dia": 4, "hasta_dia": 10}],
            "mes": "siempre",
        },
    )

    # El 2/12 el próximo cobro está entre el 4 y el 10 y vence la luz el 20/12 -> linea_cobro con rango
    resp_rango = client.get("/dashboard/fin-de-mes")
    assert resp_rango.status_code == 200, resp_rango.text
    t_rango = resp_rango.json()["tarjeta"]
    assert t_rango is not None
    assert (
        t_rango["linea_cobro"]
        == "Hasta tu próximo cobro (entre el 4 y el 10) te quedan $500.000."
    )
    respaldo_r = next(f for f in t_rango["filas"] if f["id"] == "respaldo")
    assert t_rango["linea_cobro"] not in respaldo_r["notas"]

    # Segunda persona con cuando_cobro: el 10/12 ya pasó el día de siempre (7/12) -> esperando_cobro
    u_esp = _nuevo_usuario(db, "fdm_s6_esp@test.com", ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor="1")
    cta_esp = _crear_cuenta(db, u_esp, saldo=D("500000"))
    for m in (6, 7, 8, 9, 10, 11):
        _agregar_tx(db, u_esp, cta_esp, TipoTransaccion.INGRESO, date(2026, m, 6), MILLON, "Trabajo", "Sueldo")
        _agregar_tx(db, u_esp, cta_esp, TipoTransaccion.EGRESO, date(2026, m, 15), D("300000"), "Alimentación", "Supermercado")
    _agregar_tx(db, u_esp, cta_esp, TipoTransaccion.EGRESO, date(2026, 12, 1), D("10000"), "Alimentación", "Supermercado")
    db.commit()

    estado["user"] = u_esp
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    client.put(
        "/cobros/forma",
        json={
            "cobros": [{"forma": "mes", "desde_dia": 4, "hasta_dia": 10, "arranca_mes": True}],
            "mes": "cuando_cobro",
        },
    )
    fijar_hoy(monkeypatch, date(2026, 12, 10))
    resp = client.get("/dashboard/fin-de-mes")
    assert resp.status_code == 200, resp.text
    tarjeta = resp.json()["tarjeta"]
    assert tarjeta is not None
    assert tarjeta["progreso_ciclo"]["etiqueta_der"] == "Esperando tu cobro"


# ==============================================================================
# Punto 7: Comparativa de dos meses (duracion_texto)
# ==============================================================================


def test_comparativa_duracion_texto_cerrados_actual_febrero_y_mismo_nombre(api, monkeypatch):
    """duracion_texto: dos cerrados (>=4 y <4 en feb), actual esperando y mismo mes_txt."""
    client, estado, db = api
    u = _nuevo_usuario(db, "comp_s6@test.com", ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor="5")
    u.mes_modo = "cobro"
    db.add_all(
        [
            InicioMes(usuario_id=u.id, fecha=date(2026, 10, 5), origen="cobro"),
            InicioMes(usuario_id=u.id, fecha=date(2026, 11, 4), origen="cobro"),
            InicioMes(usuario_id=u.id, fecha=date(2026, 12, 8), origen="cobro"),
        ]
    )
    db.commit()
    estado["user"] = u

    # 1. Dos cerrados con 4 días de diferencia: nov 34 días y oct 30 días
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    r1 = client.get(
        "/analisis/comparativa-ciclos",
        params={"ciclo_a": "2026-11-2026-11-04", "ciclo_b": "2026-10-2026-10-05"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["duracion_texto"] == "Noviembre duró 34 días y octubre, 30."

    # 2. Mes actual esperando cobro (lleva 34 días) vs octubre (30 días)
    u2 = _nuevo_usuario(db, "comp_act@test.com", ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor="5")
    u2.mes_modo = "cobro"
    db.add_all(
        [
            InicioMes(usuario_id=u2.id, fecha=date(2026, 10, 5), origen="cobro"),
            InicioMes(usuario_id=u2.id, fecha=date(2026, 11, 4), origen="cobro"),
        ]
    )
    db.commit()
    estado["user"] = u2
    fijar_hoy(monkeypatch, date(2026, 12, 7))
    r2 = client.get(
        "/analisis/comparativa-ciclos",
        params={"ciclo_a": "2026-11-2026-11-04", "ciclo_b": "2026-10-2026-10-05"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["duracion_texto"] == "Este mes ya lleva 34 días y octubre duró 30."

    # 3. Febrero (28 días) vs marzo (31 días) -> diferencia 3 (< 4) -> None
    u_feb = _nuevo_usuario(db, "comp_feb@test.com", ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor="1")
    estado["user"] = u_feb
    fijar_hoy(monkeypatch, date(2026, 4, 15))
    r_feb = client.get(
        "/analisis/comparativa-ciclos",
        params={"ciclo_a": "2026-03-2026-03-01", "ciclo_b": "2026-02-2026-02-01"},
    )
    assert r_feb.status_code == 200, r_feb.text
    assert r_feb.json()["duracion_texto"] is None

    # 4. Dos ciclos cerrados que dan el mismo mes_txt -> usa rango_texto
    fijar_hoy(monkeypatch, date(2026, 12, 15))
    u_dup = _nuevo_usuario(db, "comp_dup@test.com", ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor="5")
    u_dup.mes_modo = "cobro"
    db.add_all(
        [
            InicioMes(usuario_id=u_dup.id, fecha=date(2026, 10, 1), origen="cobro"),
            InicioMes(usuario_id=u_dup.id, fecha=date(2026, 10, 17), origen="cobro"),
            InicioMes(usuario_id=u_dup.id, fecha=date(2026, 11, 8), origen="cobro"),
            InicioMes(usuario_id=u_dup.id, fecha=date(2026, 12, 5), origen="cobro"),
        ]
    )
    db.commit()
    res_dup = analisis_comparativa_service.obtener_comparativa_ciclos(
        db,
        u_dup,
        ciclo_a_clave="2026-10-2026-10-17",
        ciclo_b_clave="2026-10-2026-10-01",
        hoy=date(2026, 12, 15),
    )
    assert res_dup["duracion_texto"] == "17/10 al 07/11 duró 22 días y 01/10 al 16/10, 16."


# ==============================================================================
# Punto 8: Admin ficha de la persona (mes_texto, cobros_texto, solo lectura)
# ==============================================================================


def test_admin_ficha_mes_y_cobros_sin_montos_y_solo_lectura(api_admin, monkeypatch):
    """GET /v1/admin/usuarios/{id} muestra mes_texto y cobros_texto sin montos y sin escribir nada."""
    client, estado, db = api_admin
    admin = _nuevo_usuario(db, "admin_s6@test.com", is_admin=True)
    estado["admin"] = admin

    fijar_hoy(monkeypatch, date(2026, 12, 10))
    u = _nuevo_usuario(db, "persona_admin@test.com", ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor="5")
    u.mes_modo = "cobro"
    cta = _crear_cuenta(db, u)
    # Ingresos de Sueldo (aprendido), Alquileres (dicho) y Bonos (terminado que reviviría con escritura)
    for m in (7, 8, 9, 10, 11):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, m, 5), MILLON, "Trabajo", "Sueldo")
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, m, 12), D("300000"), "Inversiones", "Alquileres")
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, m, 8), D("200000"), "Trabajo", "Bonos y extras")
    _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, 12, 8), D("200000"), "Trabajo", "Bonos y extras")
    cat_alq, sub_alq = _cat_sub(db, "Inversiones", "Alquileres")
    cat_bon, sub_bon = _cat_sub(db, "Trabajo", "Bonos y extras")
    antes_dic = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    cobro_dicho = CobroPersona(
        usuario_id=u.id,
        nombre="Depto",
        forma="mes",
        regla="12",
        moneda="ARS",
        categoria_id=cat_alq,
        subcategoria_id=sub_alq,
        arranca_mes=False,
        estado="activo",
        fecha_dicha=True,
        creado_en=antes_dic,
        actualizado_en=antes_dic,
    )
    cobro_term = CobroPersona(
        usuario_id=u.id,
        nombre="Viejo",
        forma="mes",
        regla="8",
        moneda="ARS",
        categoria_id=cat_bon,
        subcategoria_id=sub_bon,
        arranca_mes=False,
        estado="terminado",
        fecha_dicha=True,
        creado_en=antes_dic,
        actualizado_en=antes_dic,
    )
    db.add_all([cobro_dicho, cobro_term])
    db.commit()

    fijar_hoy(monkeypatch, date(2026, 12, 15))
    conteos_antes = (
        db.scalar(select(func.count(CobroPersona.id))),
        db.scalar(select(func.count(PatronPersona.id))),
        db.scalar(select(func.count(InicioMes.id))),
    )
    estados_antes = sorted(
        (c.id, c.estado, c.arranca_mes)
        for c in db.execute(select(CobroPersona).where(CobroPersona.usuario_id == u.id)).scalars().all()
    )

    resp = client.get(f"/v1/admin/usuarios/{u.id}")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]

    assert isinstance(data["mes_texto"], str) and data["mes_texto"]
    assert "Depto: El 12 de cada mes" in data["cobros_texto"]
    assert "Sueldo: El 5 de cada mes (según lo que anotó)" in data["cobros_texto"]
    for texto in [data["mes_texto"], *data["cobros_texto"]]:
        assert "$" not in texto and "US$" not in texto

    # Solo en el detalle, nunca en el listado
    resp_lista = client.get("/v1/admin/usuarios")
    assert resp_lista.status_code == 200
    for item in resp_lista.json()["data"]["usuarios"]:
        assert "mes_texto" not in item
        assert "cobros_texto" not in item

    # Ninguna fila cambió y la sesión no quedó sucia
    assert not db.dirty and not db.new and not db.deleted
    conteos_despues = (
        db.scalar(select(func.count(CobroPersona.id))),
        db.scalar(select(func.count(PatronPersona.id))),
        db.scalar(select(func.count(InicioMes.id))),
    )
    estados_despues = sorted(
        (c.id, c.estado, c.arranca_mes)
        for c in db.execute(select(CobroPersona).where(CobroPersona.usuario_id == u.id)).scalars().all()
    )
    assert conteos_despues == conteos_antes
    assert estados_despues == estados_antes

    # Usuario inexistente devuelve 404
    assert client.get(f"/v1/admin/usuarios/{uuid.uuid4()}").status_code == 404


# ==============================================================================
# Seguridad: 401 sin sesión y 404 con otra persona en todas las rutas tocadas
# ==============================================================================


def test_rutas_sin_sesion_dan_401(api_sin_sesion):
    """Todas las rutas del paso devuelven 401 sin sesión."""
    client, _ = api_sin_sesion
    id_azar = uuid.uuid4()

    llamadas = [
        ("POST", "/cobros/vista-previa", {"cobros": [], "mes": "siempre"}),
        ("POST", "/cobros", {"forma": "mes", "regla": "5"}),
        ("GET", "/cobros", None),
        ("PATCH", f"/cobros/{id_azar}", {"estado": "activo"}),
        ("POST", f"/cobros/pregunta/{id_azar}", {"respuesta": "ya_no"}),
        (
            "PUT",
            "/usuarios/me/ciclo-financiero",
            {"ciclo_tipo": "dia_fijo", "ciclo_valor": "1", "mes": "siempre"},
        ),
        ("GET", "/dashboard/fin-de-mes", None),
        ("GET", "/analisis/comparativa-ciclos", None),
        ("GET", f"/v1/admin/usuarios/{id_azar}", None),
    ]
    for metodo, ruta, cuerpo in llamadas:
        resp = client.request(metodo, ruta, json=cuerpo)
        assert resp.status_code == 401, f"{metodo} {ruta} dio {resp.status_code}"


def test_otra_persona_recibe_404_en_cobros_y_preguntas(api, monkeypatch):
    """PATCH /cobros/{id} y POST /cobros/pregunta/{id} de otra persona dan 404."""
    client, estado, db = api
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    u1 = _nuevo_usuario(db, "dueno_s6@test.com")
    u2 = _nuevo_usuario(db, "ajeno_s6@test.com")
    cta1 = _crear_cuenta(db, u1)
    for m in (7, 8, 9, 10, 11):
        _agregar_tx(db, u1, cta1, TipoTransaccion.INGRESO, date(2026, m, 5), MILLON, "Trabajo", "Sueldo")
    db.commit()

    estado["user"] = u1
    r_cobro = client.post("/cobros", json={"forma": "mes", "regla": "5"})
    cobro_id = r_cobro.json()["cobros"][0]["id"]

    fijar_hoy(monkeypatch, date(2026, 12, 10))
    preg = preguntas_cobro_service.obtener_pregunta(db, u1, hoy=date(2026, 12, 10))
    assert preg is not None

    estado["user"] = u2
    r_patch = client.patch(f"/cobros/{cobro_id}", json={"estado": "activo"})
    assert r_patch.status_code == 404
    assert _msg_error(r_patch) == "Ese cobro ya no existe."

    r_preg = client.post(
        f"/cobros/pregunta/{preg.id}", json={"respuesta": "ya_no"}
    )
    assert r_preg.status_code == 404
    assert _msg_error(r_preg) == "Esa pregunta ya no está."
