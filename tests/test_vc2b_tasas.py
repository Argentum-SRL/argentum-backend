# -*- coding: utf-8 -*-
"""Pruebas de Parte TA: tasas por cuenta, tope_tasa, USD y plazo fijo (V2b)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.database import Base
from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.tasa_entidad import TasaEntidad
from app.models.usuario import (
    AuthProvider,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services.rendimiento_billetera_service import (
    calcular_rendimiento_estimado,
)
from app.services.tasas_service import rendimiento_por_saldos, tasa_efectiva
from app.utils.fecha import TZ_ARGENTINA
from tests.reloj import fijar_hoy

HOY_TA = date(2026, 11, 20)


def _catalogo_uala(hoy: date = HOY_TA) -> dict[str, TasaEntidad]:
    """Arma el mapa de catálogo de prueba con la fila UALA fresca."""
    return {
        "UALA": TasaEntidad(
            fuente="argentinadatos_cuentas",
            clave="UALA",
            tna=Decimal("30"),
            tope=Decimal("1000000"),
            fecha_dato=hoy,
        ),
    }


def _cuenta(**kwargs) -> SimpleNamespace:
    """Construye una cuenta SimpleNamespace con defaults para Parte TA."""
    base = {
        "nombre": "Ualá",
        "entidad_id": "uala",
        "nivel_tasa": None,
        "es_efectivo": False,
        "tna": None,
        "tope_tasa": None,
        "moneda": Moneda.ARS,
        "tipo_cuenta": TipoCuenta.DIA_A_DIA,
        "pf_monto": None,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


@pytest.fixture
def db_sqlite(monkeypatch) -> Session:
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID para TA.7."""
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
    fijar_hoy(monkeypatch, HOY_TA)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        if not had_sqlite:
            specs = getattr(
                getattr(JSONB, "_compiler_dispatcher", None), "specs", None
            )
            if isinstance(specs, dict):
                specs.pop("sqlite", None)


def test_ta1_ars_catalogo_y_tope_propio():
    """TA.1: ARS día a día y apartado ahorro toman catálogo y respetan tope_tasa."""
    tasas = _catalogo_uala()
    saldo = Decimal("1000000")

    b_dia = _cuenta(tipo_cuenta=TipoCuenta.DIA_A_DIA)
    te_dia = tasa_efectiva(b_dia, tasas, saldo, HOY_TA)
    assert te_dia.tna == Decimal("30")
    assert te_dia.origen == "automatica"
    assert te_dia.clave == "UALA"
    assert te_dia.tope == Decimal("1000000")

    b_dia_tope = _cuenta(
        tipo_cuenta=TipoCuenta.DIA_A_DIA, tope_tasa=Decimal("500000")
    )
    te_dia_tope = tasa_efectiva(b_dia_tope, tasas, saldo, HOY_TA)
    assert te_dia_tope.tna == Decimal("30")
    assert te_dia_tope.origen == "automatica"
    assert te_dia_tope.clave == "UALA"
    assert te_dia_tope.tope == Decimal("500000")

    # Igual para un apartado de ahorro en pesos
    b_ap = _cuenta(
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
    )
    te_ap = tasa_efectiva(b_ap, tasas, saldo, HOY_TA)
    assert te_ap.tna == Decimal("30")
    assert te_ap.origen == "automatica"
    assert te_ap.clave == "UALA"
    assert te_ap.tope == Decimal("1000000")

    b_ap_tope = _cuenta(
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        tope_tasa=Decimal("500000"),
    )
    te_ap_tope = tasa_efectiva(b_ap_tope, tasas, saldo, HOY_TA)
    assert te_ap_tope.tna == Decimal("30")
    assert te_ap_tope.origen == "automatica"
    assert te_ap_tope.clave == "UALA"
    assert te_ap_tope.tope == Decimal("500000")

    # También cuando la tasa está vieja o falta la fila, tope_tasa propio pisa el tope
    tasas_vieja = {
        "UALA": TasaEntidad(
            fuente="argentinadatos_cuentas",
            clave="UALA",
            tna=Decimal("30"),
            tope=Decimal("1000000"),
            fecha_dato=HOY_TA - timedelta(days=10),
        )
    }
    te_vieja = tasa_efectiva(b_dia_tope, tasas_vieja, saldo, HOY_TA)
    assert te_vieja.vieja is True
    assert te_vieja.tna is None
    assert te_vieja.tope == Decimal("500000")

    te_sin_fila = tasa_efectiva(b_dia_tope, {}, saldo, HOY_TA)
    assert te_sin_fila.tna is None
    assert te_sin_fila.clave == "UALA"
    assert te_sin_fila.tope == Decimal("500000")


def test_ta2_usd_sin_tna_no_toma_catalogo():
    """TA.2: cuenta USD sin tna manual no toma la tasa del catálogo en pesos."""
    tasas = _catalogo_uala()
    for mon in (Moneda.USD, "USD"):
        b_usd = _cuenta(moneda=mon, tna=None)
        te = tasa_efectiva(b_usd, tasas, Decimal("5000"), HOY_TA)
        assert te.tna is None
        assert te.origen is None
        assert te.clave is None
        assert te.tope is None
        assert te.entidad_id == "uala"


def test_ta3_usd_con_tna_manual_y_tope():
    """TA.3: cuenta USD con tna manual usa origen manual y respeta tope_tasa."""
    tasas = _catalogo_uala()
    b_sin_tope = _cuenta(moneda=Moneda.USD, tna=Decimal("2"), tope_tasa=None)
    te_sin = tasa_efectiva(b_sin_tope, tasas, Decimal("5000"), HOY_TA)
    assert te_sin.tna == Decimal("2")
    assert te_sin.origen == "manual"
    assert te_sin.tope is None

    b_con_tope = _cuenta(
        moneda=Moneda.USD, tna=Decimal("2"), tope_tasa=Decimal("10000")
    )
    te_con = tasa_efectiva(b_con_tope, tasas, Decimal("5000"), HOY_TA)
    assert te_con.tna == Decimal("2")
    assert te_con.origen == "manual"
    assert te_con.tope == Decimal("10000")


def test_ta4_ars_tna_manual_sin_tope():
    """TA.4: cuenta ARS con tna manual 35 sin tope_tasa mantiene origen manual y tope None."""
    tasas = _catalogo_uala()
    b_ars = _cuenta(moneda=Moneda.ARS, tna=Decimal("35"), tope_tasa=None)
    te = tasa_efectiva(b_ars, tasas, Decimal("500000"), HOY_TA)
    assert te.tna == Decimal("35")
    assert te.origen == "manual"
    assert te.tope is None


def test_ta5_plazo_fijo_ignora_catalogo_y_tope_tasa():
    """TA.5: plazo fijo usa su tna, origen plazo_fijo y no aplica tope_tasa ni catálogo."""
    tasas = _catalogo_uala()
    b_pf = _cuenta(
        tipo_cuenta=TipoCuenta.INVERSION,
        pf_monto=Decimal("1000000"),
        tna=Decimal("30"),
        tope_tasa=Decimal("5"),
    )
    te = tasa_efectiva(b_pf, tasas, Decimal("1000000"), HOY_TA)
    assert te.tna == Decimal("30")
    assert te.origen == "plazo_fijo"
    assert te.clave is None
    assert te.tope is None


def test_ta6_objeto_en_memoria_router_billeteras():
    """TA.6: objeto Billetera en memoria sin moneda/tipo_cuenta/tope_tasa/pf_monto."""
    tasas = _catalogo_uala()
    b_mem = Billetera(
        es_efectivo=False,
        entidad_id="uala",
        nivel_tasa=None,
        tna=None,
        saldo_actual=Decimal("500000"),
    )
    te = tasa_efectiva(b_mem, tasas, Decimal("500000"), HOY_TA)
    assert te.tna == Decimal("30")
    assert te.origen == "automatica"
    assert te.tope == Decimal("1000000")


def test_ta7_rendimiento_con_tope_propio(db_sqlite: Session):
    """TA.7: rendimiento_por_saldos y calcular_rendimiento_estimado con tope_tasa 500.000."""
    saldos = {
        HOY_TA - timedelta(days=i): Decimal("1000000.00") for i in range(1, 31)
    }
    rend_puro = rendimiento_por_saldos(
        saldos, tna=Decimal("36.5"), tope=Decimal("500000")
    )
    assert rend_puro == Decimal("15000.00")

    usuario = Usuario(
        id=uuid.uuid4(),
        email="ta7@argentum.com",
        nombre="Usuario TA7",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    db_sqlite.add(usuario)
    db_sqlite.flush()

    hace_30 = datetime.combine(
        HOY_TA - timedelta(days=30), time(12, 0), tzinfo=TZ_ARGENTINA
    )
    billetera = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        nombre="Ualá",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("1000000.00"),
        saldo_actual=Decimal("1000000.00"),
        es_efectivo=False,
        entidad_id="uala",
        tope_tasa=Decimal("500000.00"),
        fecha_creacion=hace_30,
    )
    fila_uala = TasaEntidad(
        fuente="argentinadatos_cuentas",
        clave="UALA",
        tna=Decimal("36.5000"),
        tope=Decimal("1000000.00"),
        fecha_dato=HOY_TA,
    )
    db_sqlite.add_all([billetera, fila_uala])
    db_sqlite.commit()

    resp = calcular_rendimiento_estimado(db_sqlite, usuario.id, billetera.id)
    assert resp.rendimiento_estimado == Decimal("15000.00")
    assert resp.tope == Decimal("500000.00")
    assert resp.dias_transcurridos == 30
    assert resp.origen_tasa == "automatica"
