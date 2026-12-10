"""
tests/test_ve_tasas.py — VE: tasas automáticas (decisión D-TNA de Sebastián, 09/12/2026).

- Tasa de plazo fijo por banco: ArgentinaDatos (tasas/plazoFijo) y, si falta, el BCRA
  (Transparencia, PlazosFijos, TEA pasada a TNA a 30 días). Se guarda en tasas_entidades
  con el job diario de siempre; se propone al crear un plazo fijo (web y WhatsApp).
- Tasa manual: billeteras.fecha_tna guarda el día en que se cargó o confirmó; a los 30 días
  el rendimiento estimado pide revisarla (revisar_tasa).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import importlib.util
from pathlib import Path
import uuid
from uuid import uuid4

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.core.entidades import ENTIDADES
from app.core.entidades_plazo_fijo import (
    PLAZO_FIJO_ENTIDADES,
    clave_plazo_fijo,
    entidad_por_codigo_bcra,
    entidad_por_nombre_argentinadatos,
)
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.main import app
from app.models.billetera import Billetera, ModalidadPlazoFijo
from app.models.tasa_entidad import TasaEntidad
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.routers.billeteras import CrearBilleteraRequest, create_billetera, update_billetera
from app.routers.whatsapp.plazo_fijo_wpp import TEXTO_PF_FALTA_DATO
from app.schemas.billetera import BilleteraUpdate
from app.services import rendimiento_billetera_service
from app.services.rendimiento_billetera_service import calcular_rendimiento_estimado
from app.services.tasas_service import (
    FUENTE_PF_ARGENTINADATOS,
    FUENTE_PF_BCRA,
    actualizar_tasas,
    tasa_plazo_fijo,
    tna_desde_tea,
)
from app.utils import fecha as fecha_utils
from app.utils.fecha import TZ_ARGENTINA
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _enviar,
    _escenario,
    _ia,
    _entorno_seguro,
    db_fixture,
)
from tests.wpp_familias_helpers import instalar_enviados

_ = (_FIXTURES, _entorno_seguro, db_fixture)

HOY_WPP = date(2026, 11, 19)
NADA = {
    "intent": "desconocido",
    "entidades": {},
    "confianza": 1.0,
    "respuesta_usuario": "No te entendí.",
}


# -----------------------------------------------------------------------------
# Base SQLite propia para servicio y API
# -----------------------------------------------------------------------------
@pytest.fixture(name="sdb")
def sdb_fixture(monkeypatch):
    """Sesión SQLite en memoria con todas las tablas."""
    orig = types.Uuid.bind_processor

    def _seguro(self, dialect):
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

    monkeypatch.setattr(types.Uuid, "bind_processor", _seguro)
    import sqlite3
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    sesion = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    yield sesion
    sesion.close()
    engine.dispose()


def _usuario(db: Session) -> Usuario:
    u = Usuario(
        id=uuid4(), email="ve@argentum.com", nombre="Usuario", apellido="VE",
        telefono="+5491100000077", telefono_normalizado="5491100000077",
        password_hash="x", rol=RolUsuario.USUARIO, estado=EstadoUsuario.ACTIVO,
        auth_provider=AuthProvider.EMAIL, moneda_principal=Moneda.ARS,
    )
    db.add(u)
    db.commit()
    return u


def _fila_pf(db: Session, fuente: str, ent: str, tna: str, fecha: date) -> None:
    db.add(TasaEntidad(
        fuente=fuente, clave=clave_plazo_fijo(ent), tna=Decimal(tna), fecha_dato=fecha,
        fecha_consulta=datetime.combine(fecha, time(10, 0), tzinfo=TZ_ARGENTINA),
    ))
    db.commit()


DATA_AD_PF = [
    {"entidad": "BANCO DE GALICIA Y BUENOS AIRES S.A.", "tnaClientes": 0.1825,
     "tnaNoClientes": 0},
    {"entidad": "BANCO DE LA PROVINCIA DE BUENOS AIRES", "tnaClientes": 0.21,
     "tnaNoClientes": 0.22, "condicionesCorto": "Clientes"},
    {"entidad": "Brubank", "tnaClientes": 0, "tnaNoClientes": 0.17},
    {"entidad": "BANCO DE LA NACION ARGENTINA", "tnaClientes": 0, "tnaNoClientes": 0},
    {"entidad": "BANCO BICA S.A.", "tnaClientes": 0.24, "tnaNoClientes": 0.24},
]
DATA_BCRA_PF = {
    "status": 200,
    "results": [
        {"codigoEntidad": 27, "nombreCompleto": "PLAZO FIJO TRADICIONAL EN PESOS",
         "tasaEfectivaAnualMinima": 21.5, "fechaInformacion": "2026-12-01"},
        {"codigoEntidad": 27, "nombreCompleto": "PLAZO FIJO TRADICIONAL HOME BANKING PESOS",
         "tasaEfectivaAnualMinima": 22.0, "fechaInformacion": "2026-11-28"},
        {"codigoEntidad": 27, "nombreCompleto": "PLAZO FIJO TRADICIONAL EN DOLARES",
         "tasaEfectivaAnualMinima": 40.0, "fechaInformacion": "2026-12-01"},
        {"codigoEntidad": 27, "nombreCompleto": "PLAZO FIJO UVA PRECANCELABLE",
         "tasaEfectivaAnualMinima": 35.0, "fechaInformacion": "2026-12-01"},
        {"codigoEntidad": 7, "nombreCompleto": "PLAZO FIJO TRADICIONAL",
         "tasaEfectivaAnualMinima": 19.86, "fechaInformacion": "2026-11-26"},
        {"codigoEntidad": 999, "nombreCompleto": "PLAZO FIJO TRADICIONAL",
         "tasaEfectivaAnualMinima": 30.0, "fechaInformacion": "2026-11-26"},
    ],
}


def _cliente(pf_ad=True, pf_bcra=True) -> httpx.Client:
    def handler(request: httpx.Request):
        url = str(request.url)
        if "fci/otros/ultimo" in url:
            return httpx.Response(200, json=[])
        if "mercadoDinero" in url:
            return httpx.Response(200, json=[])
        if "tasas/plazoFijo" in url and pf_ad:
            return httpx.Response(200, json=DATA_AD_PF)
        if "transparencia/v1.0/PlazosFijos" in url and pf_bcra:
            return httpx.Response(200, json=DATA_BCRA_PF)
        return httpx.Response(500)
    return httpx.Client(transport=httpx.MockTransport(handler))


# -----------------------------------------------------------------------------
# Catálogo y conversión
# -----------------------------------------------------------------------------
def test_ve1_catalogo_y_tea_a_tna():
    """VE.1: ids del catálogo, nombres normalizados, códigos del BCRA y TEA → TNA."""
    assert set(PLAZO_FIJO_ENTIDADES) <= set(ENTIDADES)
    assert entidad_por_nombre_argentinadatos("Banco de Galicia y Buenos Aires S.A.") == "galicia"
    assert entidad_por_nombre_argentinadatos("BANCO BICA S.A.") is None
    assert entidad_por_codigo_bcra("27") == "supervielle"
    assert entidad_por_codigo_bcra(999) is None and entidad_por_codigo_bcra(None) is None
    assert tna_desde_tea(Decimal("19.86")) == Decimal("18.2510")
    assert tna_desde_tea(Decimal("22")) == Decimal("20.0485")
    assert clave_plazo_fijo("galicia") == "PF galicia"


# -----------------------------------------------------------------------------
# Job diario
# -----------------------------------------------------------------------------
def test_ve2_job_guarda_las_dos_fuentes(sdb):
    """VE.2: ArgentinaDatos (clientes; si 0, no clientes) y BCRA (la TEA más alta en pesos)."""
    res = actualizar_tasas(sdb, cliente=_cliente(), commit=True)
    assert res["plazo_fijo"] == {"nuevas": 5, "actualizadas": 0}
    filas = {
        (f.fuente, f.clave): f for f in sdb.execute(select(TasaEntidad)).scalars().all()
    }
    gal = filas[(FUENTE_PF_ARGENTINADATOS, "PF galicia")]
    assert gal.tna == Decimal("18.2500")
    prov = filas[(FUENTE_PF_ARGENTINADATOS, "PF provincia")]
    assert prov.tna == Decimal("21.0000") and prov.condiciones == "Clientes"
    assert filas[(FUENTE_PF_ARGENTINADATOS, "PF brubank")].tna == Decimal("17.0000")
    assert (FUENTE_PF_ARGENTINADATOS, "PF nacion") not in filas
    sup = filas[(FUENTE_PF_BCRA, "PF supervielle")]
    assert sup.tna == tna_desde_tea(Decimal("22")) and sup.fecha_dato == date(2026, 11, 28)
    gal_b = filas[(FUENTE_PF_BCRA, "PF galicia")]
    assert gal_b.tna == Decimal("18.2510") and gal_b.fecha_dato == date(2026, 11, 26)
    res2 = actualizar_tasas(sdb, cliente=_cliente(), commit=True)
    assert res2["plazo_fijo"] == {"nuevas": 0, "actualizadas": 5}


def test_ve3_si_falla_una_fuente_sigue_con_la_otra(sdb):
    """VE.3: sin las fuentes de plazo fijo el job no falla; sin una, guarda la otra."""
    res = actualizar_tasas(sdb, cliente=_cliente(pf_ad=False, pf_bcra=False), commit=True)
    assert res["plazo_fijo"] == {"nuevas": 0, "actualizadas": 0}
    res = actualizar_tasas(sdb, cliente=_cliente(pf_ad=False), commit=True)
    assert res["plazo_fijo"]["nuevas"] == 2
    fuentes = {f.fuente for f in sdb.execute(select(TasaEntidad)).scalars().all()}
    assert fuentes == {FUENTE_PF_BCRA}


def test_ve4_tasa_que_se_propone(sdb):
    """VE.4: la más reciente con hasta 30 días; empate → ArgentinaDatos; vieja → None."""
    hoy = date(2026, 12, 10)
    assert tasa_plazo_fijo(sdb, "galicia", hoy) is None
    assert tasa_plazo_fijo(sdb, None, hoy) is None
    _fila_pf(sdb, FUENTE_PF_BCRA, "galicia", "18.2510", date(2026, 11, 26))
    t = tasa_plazo_fijo(sdb, "galicia", hoy)
    assert t.tna == Decimal("18.2510") and t.fuente == FUENTE_PF_BCRA
    _fila_pf(sdb, FUENTE_PF_ARGENTINADATOS, "galicia", "18.0000", date(2026, 11, 26))
    t = tasa_plazo_fijo(sdb, "galicia", hoy)
    assert t.fuente == FUENTE_PF_ARGENTINADATOS and t.tna == Decimal("18.0000")
    _fila_pf(sdb, FUENTE_PF_BCRA, "galicia", "19.0000", date(2026, 12, 9))
    assert tasa_plazo_fijo(sdb, "galicia", hoy).tna == Decimal("19.0000")
    _fila_pf(sdb, FUENTE_PF_ARGENTINADATOS, "galicia", "25.0000", date(2026, 12, 11))
    assert tasa_plazo_fijo(sdb, "galicia", hoy).tna == Decimal("19.0000")
    assert tasa_plazo_fijo(sdb, "galicia", date(2027, 1, 9)).tna == Decimal("25.0000")
    assert tasa_plazo_fijo(sdb, "galicia", date(2027, 1, 11)) is None


def test_ve5_api_tasa_plazo_fijo(sdb):
    """VE.5: GET /billeteras/tasa-plazo-fijo devuelve la tasa de hoy o tna nula."""
    u = _usuario(sdb)
    hoy = fecha_utils.hoy_argentina()
    _fila_pf(sdb, FUENTE_PF_ARGENTINADATOS, "galicia", "18.2500", hoy)
    app.dependency_overrides[get_db] = lambda: sdb
    app.dependency_overrides[get_current_user] = lambda: u
    try:
        c = TestClient(app)
        r = c.get("/billeteras/tasa-plazo-fijo", params={"entidad_id": "galicia"})
        assert r.status_code == 200
        body = r.json()
        assert body["entidad_id"] == "galicia" and Decimal(str(body["tna"])) == Decimal("18.25")
        assert body["fecha_dato"] == hoy.isoformat() and body["fuente"] == "argentinadatos_pf"
        r = c.get("/billeteras/tasa-plazo-fijo", params={"entidad_id": "macro"})
        assert r.status_code == 200 and r.json()["tna"] is None
    finally:
        app.dependency_overrides.clear()


# -----------------------------------------------------------------------------
# Tasa manual: fecha y recordatorio
# -----------------------------------------------------------------------------
def test_ve6_fecha_de_la_tasa_manual(sdb):
    """VE.6: alta y edición guardan el día de la tasa manual; sin tasa o plazo fijo, None."""
    u = _usuario(sdb)
    hoy = fecha_utils.hoy_argentina()
    b = create_billetera(
        CrearBilleteraRequest(nombre="Ualá", moneda=Moneda.ARS, bank_id="uala",
                              tna=Decimal("30")),
        db=sdb, current_user=u,
    )
    assert b.fecha_tna == hoy
    b.fecha_tna = hoy - timedelta(days=40)
    sdb.commit()
    b = update_billetera(str(b.id), BilleteraUpdate(tna=Decimal("30")), db=sdb, current_user=u)
    assert b.fecha_tna == hoy
    b = update_billetera(str(b.id), BilleteraUpdate(tna=None), db=sdb, current_user=u)
    assert b.tna is None and b.fecha_tna is None
    sin = create_billetera(
        CrearBilleteraRequest(nombre="Brubank", moneda=Moneda.ARS, bank_id="brubank"),
        db=sdb, current_user=u,
    )
    assert sin.fecha_tna is None
    pf = create_billetera(
        CrearBilleteraRequest(
            nombre="Galicia", moneda=Moneda.ARS, bank_id="galicia", tna=Decimal("18"),
            tipo_cuenta="inversion", es_inversion=True, pf_monto=Decimal("100000"),
            pf_fecha_constitucion=hoy, pf_fecha_vencimiento=hoy + timedelta(days=30),
            pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
        ),
        db=sdb, current_user=u,
    )
    assert pf.fecha_tna is None
    pf = update_billetera(str(pf.id), BilleteraUpdate(tna=Decimal("19")), db=sdb,
                          current_user=u)
    assert pf.tna == Decimal("19") and pf.fecha_tna is None


def test_ve7_revisar_tasa_a_los_30_dias(sdb, monkeypatch):
    """VE.7: tasa manual de hace 29 días no pide revisar; de 30, sí; la automática, nunca."""
    hoy = date(2026, 12, 10)
    monkeypatch.setattr(rendimiento_billetera_service, "hoy_argentina", lambda: hoy)
    u = _usuario(sdb)
    creada = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    manual = Billetera(
        id=uuid4(), usuario_id=u.id, nombre="Ualá", moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000"), saldo_actual=Decimal("100000"), entidad_id="uala",
        tna=Decimal("30"), fecha_tna=hoy - timedelta(days=29), fecha_creacion=creada,
    )
    auto = Billetera(
        id=uuid4(), usuario_id=u.id, nombre="Brubank", moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000"), saldo_actual=Decimal("100000"),
        entidad_id="brubank", fecha_creacion=creada,
    )
    sdb.add_all([manual, auto])
    sdb.add(TasaEntidad(fuente="argentinadatos_cuentas", clave="BRUBANK", tna=Decimal("27"),
                        fecha_dato=hoy, fecha_consulta=creada))
    sdb.commit()
    r = calcular_rendimiento_estimado(sdb, u.id, manual.id)
    assert r.origen_tasa == "manual" and r.fecha_tasa_manual == hoy - timedelta(days=29)
    assert r.revisar_tasa is False
    manual.fecha_tna = hoy - timedelta(days=30)
    sdb.commit()
    r = calcular_rendimiento_estimado(sdb, u.id, manual.id)
    assert r.revisar_tasa is True
    manual.fecha_tna = None
    sdb.commit()
    assert calcular_rendimiento_estimado(sdb, u.id, manual.id).revisar_tasa is True
    r = calcular_rendimiento_estimado(sdb, u.id, auto.id)
    assert r.origen_tasa == "automatica" and r.fecha_dato_tasa == hoy
    assert r.fecha_tasa_manual is None and r.revisar_tasa is False


# -----------------------------------------------------------------------------
# WhatsApp: plazo fijo sin tasa
# -----------------------------------------------------------------------------
def test_ve8_wpp_plazo_fijo_sin_tasa_usa_la_de_hoy(db, monkeypatch):
    """VE.8: sin tasa, propone la de hoy del banco; con Sí lo crea con esa tasa."""
    esc = _escenario(db)
    _fila_pf(db, FUENTE_PF_ARGENTINADATOS, "santander", "18.0000", HOY_WPP)
    _fila_pf(db, FUENTE_PF_BCRA, "galicia", "18.2510", HOY_WPP - timedelta(days=10))
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "hice un plazo fijo de 500000 en galicia a 30 dias")
    pregunta = "¿Creo el plazo fijo en Galicia de $500.000 a 30 días al 18,25%, la tasa de hoy?"
    assert enviados[-1] == pregunta
    assert problemas_texto_wpp(pregunta) == []
    _enviar(TEL, "sí")
    assert enviados[-1].startswith("Listo. Creé Galicia · Plazo fijo 2 con $500.000.")
    db.expire_all()
    pf = db.execute(
        select(Billetera).where(
            Billetera.nombre == "Plazo fijo 2",
            Billetera.contenedor_id == esc["pesos"].contenedor_id,
        )
    ).scalar_one()
    assert pf.tna == Decimal("18.25") and pf.fecha_tna is None
    _enviar(TEL, "hice un plazo fijo de 200000 en santander a 30 dias al 20%")
    assert enviados[-1] == "¿Creo el plazo fijo en Santander de $200.000 a 30 días al 20%?"


def test_ve9_wpp_sin_tasa_y_sin_dato_pide_la_tasa(db, monkeypatch):
    """VE.9: UVA, dólares, banco sin dato o dato de más de 30 días: pide la tasa."""
    _escenario(db)
    _fila_pf(db, FUENTE_PF_ARGENTINADATOS, "galicia", "18.0000", HOY_WPP)
    _fila_pf(db, FUENTE_PF_ARGENTINADATOS, "santander", "18.0000",
             HOY_WPP - timedelta(days=31))
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    for texto in (
        "hice un plazo fijo uva de 500000 en galicia a 90 dias",
        "hice un plazo fijo de 1000 dolares en galicia a 30 dias",
        "hice un plazo fijo de 500000 en santander a 30 dias",
        "hice un plazo fijo de 500000 en macro a 30 dias",
    ):
        _enviar(TEL, texto)
        assert enviados[-1] == TEXTO_PF_FALTA_DATO, texto


# -----------------------------------------------------------------------------
# Migración
# -----------------------------------------------------------------------------
def _migracion():
    versiones = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    ruta = versiones / "e7f1a3c5b9d2_ve_fecha_tna.py"
    spec = importlib.util.spec_from_file_location("mig_e7f1a3c5b9d2", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ve10_migracion_fecha_tna():
    """VE.10: head único e7f1a3c5b9d2; completa fecha_tna solo con tasa manual sin plazo fijo."""
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "alembic")
    )
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["e7f1a3c5b9d2"]
    assert script.get_revision("e7f1a3c5b9d2").down_revision == "c5d9e3a7f1b2"
    mod = _migracion()
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE billeteras (id INTEGER PRIMARY KEY, tna NUMERIC, "
                          "pf_monto NUMERIC)"))
        conn.execute(text("INSERT INTO billeteras VALUES (1, 30, NULL), (2, NULL, NULL), "
                          "(3, 18, 100000)"))
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        filas = dict(conn.execute(text("SELECT id, fecha_tna FROM billeteras")).all())
        assert filas[1] is not None and filas[2] is None and filas[3] is None
        with Operations.context(MigrationContext.configure(conn)):
            mod.downgrade()
        cols = [c["name"] for c in inspect(conn).get_columns("billeteras")]
        assert "fecha_tna" not in cols
