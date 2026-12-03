"""Pruebas de modelo, migración y puerta única (Partes M y H — fase_vc1_modelo)."""
from __future__ import annotations

from pathlib import Path

from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

RAIZ = Path(__file__).resolve().parents[1]


def test_mg1_alembic_head_unico_vc1():
    """MG.1: alembic heads tiene un único head a7c3e9b1d5f2 con down_revision b8d0f2a4c6e1."""
    ini_path = RAIZ / "alembic.ini"
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(RAIZ / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)

    assert script.get_heads() == ["c5d9e3a7f1b2"]
    rev = script.get_revision("a7c3e9b1d5f2")
    assert rev is not None
    assert rev.down_revision == "b8d0f2a4c6e1"


def test_mg3_migracion_vc1_en_sqlite():
    """MG.3: upgrade y downgrade corren en SQLite con 3 billeteras → 2 contenedores."""
    ini_path = RAIZ / "alembic.ini"
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(RAIZ / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)
    rev = script.get_revision("a7c3e9b1d5f2")
    assert rev is not None

    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text("CREATE TABLE usuarios (id TEXT PRIMARY KEY)")
            )
            conn.execute(
                text("CREATE TABLE metas (id TEXT PRIMARY KEY)")
            )
            conn.execute(
                text(
                    "CREATE TABLE billeteras ("
                    "id TEXT PRIMARY KEY, "
                    "usuario_id TEXT NOT NULL, "
                    "nombre VARCHAR(100) NOT NULL, "
                    "moneda VARCHAR(10) NOT NULL, "
                    "estado VARCHAR(20) NOT NULL, "
                    "es_efectivo BOOLEAN NOT NULL DEFAULT 0, "
                    "es_inversion BOOLEAN NOT NULL DEFAULT 0, "
                    "es_principal BOOLEAN NOT NULL DEFAULT 0, "
                    "entidad_id VARCHAR(50), "
                    "fecha_creacion TEXT NOT NULL)"
                )
            )
            uid = "00000000-0000-0000-0000-000000000001"
            conn.execute(
                text("INSERT INTO usuarios (id) VALUES (:uid)"), {"uid": uid}
            )
            conn.execute(
                text(
                    "INSERT INTO billeteras ("
                    "id, usuario_id, nombre, moneda, estado, es_efectivo, "
                    "es_inversion, es_principal, entidad_id, fecha_creacion"
                    ") VALUES "
                    "('00000000-0000-0000-0000-000000000011', :uid, 'Galicia', "
                    "'ARS', 'activa', 0, 0, 1, 'galicia', '2026-06-01T15:00:00+00:00'), "
                    "('00000000-0000-0000-0000-000000000012', :uid, 'Galicia USD', "
                    "'USD', 'activa', 0, 0, 0, 'galicia', '2026-06-02T15:00:00+00:00'), "
                    "('00000000-0000-0000-0000-000000000013', :uid, 'Efectivo Pesos', "
                    "'ARS', 'activa', 1, 0, 0, NULL, '2026-06-03T15:00:00+00:00')"
                ),
                {"uid": uid},
            )

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.upgrade()

            tablas_up = set(inspect(conn).get_table_names())
            assert "contenedores" in tablas_up
            assert "metas_cuentas" in tablas_up

            conts = conn.execute(
                text("SELECT nombre, es_efectivo, origen FROM contenedores ORDER BY orden")
            ).fetchall()
            assert len(conts) == 2
            assert conts[0][0] == "Galicia"
            assert conts[0][2] == "union_automatica"
            assert conts[1][0] == "Efectivo"
            assert bool(conts[1][1]) is True
            assert conts[1][2] == "migracion"

            nulos = conn.execute(
                text("SELECT count(*) FROM billeteras WHERE contenedor_id IS NULL")
            ).scalar()
            assert nulos == 0

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.downgrade()

            tablas_down = set(inspect(conn).get_table_names())
            assert "contenedores" not in tablas_down
            assert "metas_cuentas" not in tablas_down
            cols_down = {c["name"] for c in inspect(conn).get_columns("billeteras")}
            assert "contenedor_id" not in cols_down
            assert "tipo_cuenta" not in cols_down
            total_b = conn.execute(text("SELECT count(*) FROM billeteras")).scalar()
            assert total_b == 3
    finally:
        engine.dispose()


# =============================================================================
# PARTE H — PUERTA ÚNICA (HK.1 a HK.11, SQLite en memoria)
# =============================================================================

from datetime import date, datetime  # noqa: E402
from decimal import Decimal  # noqa: E402
from types import SimpleNamespace  # noqa: E402
import uuid  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
import sqlalchemy.types as sa_types  # noqa: E402

from app.core.database import Base  # noqa: E402
from app.models.billetera import (  # noqa: E402
    Billetera,
    EstadoBilletera,
    TipoCuenta,
)
from app.models.contenedor import Contenedor, OrigenContenedor  # noqa: E402
from app.models.tarjeta_credito import (  # noqa: E402
    EstadoTarjeta,
    RedTarjeta,
    TarjetaCredito,
)
from app.models.usuario import (  # noqa: E402
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services import conciliacion_service, usuario_service  # noqa: E402
from app.services.cuentas_service import verificar_invariantes  # noqa: E402
import app.services.dias_habiles_service as dias_habiles_svc  # noqa: E402
from app.utils.fecha import TZ_ARGENTINA  # noqa: E402
from scripts.demo.catalogo import CatalogoDemo  # noqa: E402
from scripts.seed_categorias import seed_categorias  # noqa: E402
from scripts.testingadmin.datos_base import CatalogoEntidades  # noqa: E402


@pytest.fixture
def db_sqlite(monkeypatch):
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID para tests de Parte H."""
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

    import sqlite3

    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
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


def _nuevo_usuario(db: Session, sufijo: str = "1") -> Usuario:
    """Crea y guarda un usuario de prueba en SQLite."""
    u = Usuario(
        id=uuid.uuid4(),
        email=f"vc1_hk_{sufijo}_{uuid.uuid4().hex[:6]}@test.com",
        nombre=f"Usuario {sufijo}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_hk1_crear_billeteras_efectivo_default(db_sqlite: Session):
    """HK.1: crear_billeteras_efectivo_default crea 1 contenedor Efectivo con 2 cuentas."""
    u = _nuevo_usuario(db_sqlite, "hk1")
    usuario_service.crear_billeteras_efectivo_default(db_sqlite, u.id)

    conts = (
        db_sqlite.execute(select(Contenedor).where(Contenedor.usuario_id == u.id))
        .scalars()
        .all()
    )
    assert len(conts) == 1
    c = conts[0]
    assert c.nombre == "Efectivo"
    assert c.es_efectivo is True
    assert c.origen == OrigenContenedor.ALTA
    assert c.aviso_union_pendiente is False
    assert c.estado == "activa"

    bills = (
        db_sqlite.execute(
            select(Billetera)
            .where(Billetera.usuario_id == u.id)
            .order_by(Billetera.orden_en_contenedor)
        )
        .scalars()
        .all()
    )
    assert len(bills) == 2
    assert {b.nombre for b in bills} == {"Efectivo Pesos", "Efectivo Dólares"}
    assert all(b.contenedor_id == c.id for b in bills)
    assert all(b.principal_de_moneda is True for b in bills)

    # Llamarla otra vez no crea nada
    usuario_service.crear_billeteras_efectivo_default(db_sqlite, u.id)
    assert (
        len(
            db_sqlite.execute(
                select(Contenedor).where(Contenedor.usuario_id == u.id)
            )
            .scalars()
            .all()
        )
        == 1
    )
    assert (
        len(
            db_sqlite.execute(
                select(Billetera).where(Billetera.usuario_id == u.id)
            )
            .scalars()
            .all()
        )
        == 2
    )
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk2_nueva_cuenta_entra_a_contenedor_existente(db_sqlite: Session):
    """HK.2: cuenta USD de Galicia entra al contenedor Galicia existente en orden 1."""
    u = _nuevo_usuario(db_sqlite, "hk2")
    b_ars = Billetera(
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        entidad_id="galicia",
    )
    db_sqlite.add(b_ars)
    db_sqlite.commit()
    db_sqlite.refresh(b_ars)
    assert b_ars.principal_de_moneda is True
    assert b_ars.orden_en_contenedor == 0

    b_usd = Billetera(
        usuario_id=u.id,
        nombre="Galicia USD",
        moneda=Moneda.USD,
        entidad_id="galicia",
    )
    db_sqlite.add(b_usd)
    db_sqlite.commit()
    db_sqlite.refresh(b_ars)
    db_sqlite.refresh(b_usd)

    assert b_usd.contenedor_id == b_ars.contenedor_id
    assert b_usd.orden_en_contenedor == 1
    assert b_usd.principal_de_moneda is True
    assert b_ars.principal_de_moneda is True
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk3_cuenta_sin_entidad_crea_contenedor_nuevo(db_sqlite: Session):
    """HK.3: cuenta nueva sin entidad crea contenedor propio con orden = mayor + 1."""
    u = _nuevo_usuario(db_sqlite, "hk3")
    b1 = Billetera(usuario_id=u.id, nombre="Galicia", moneda=Moneda.ARS, entidad_id="galicia")
    db_sqlite.add(b1)
    db_sqlite.commit()

    b2 = Billetera(usuario_id=u.id, nombre="Mi alcancía", moneda=Moneda.ARS)
    db_sqlite.add(b2)
    db_sqlite.commit()
    db_sqlite.refresh(b2)

    cont2 = db_sqlite.get(Contenedor, b2.contenedor_id)
    assert cont2 is not None
    assert cont2.nombre == "Mi alcancía"
    assert cont2.entidad_id is None
    assert cont2.origen == OrigenContenedor.ALTA
    assert cont2.orden == 1
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk4_persona_y_cuenta_en_el_mismo_flush(db_sqlite: Session):
    """HK.4: Usuario nuevo y Billetera(usuario=u) en el mismo flush funcionan."""
    u = Usuario(
        email=f"vc1_hk4_{uuid.uuid4().hex[:6]}@test.com",
        nombre="Persona Nueva",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    b = Billetera(usuario=u, nombre="Cuenta Sueldo", moneda=Moneda.ARS)
    db_sqlite.add_all([u, b])
    db_sqlite.commit()
    db_sqlite.refresh(u)
    db_sqlite.refresh(b)

    assert b.usuario_id == u.id
    assert b.contenedor_id is not None
    cont = db_sqlite.get(Contenedor, b.contenedor_id)
    assert cont is not None
    assert cont.usuario_id == u.id
    assert cont.nombre == "Cuenta Sueldo"
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk5_dos_cuentas_efectivo_mismo_flush(db_sqlite: Session):
    """HK.5: Dos cuentas de efectivo nuevas en el mismo flush comparten 1 contenedor."""
    u = _nuevo_usuario(db_sqlite, "hk5")
    b1 = Billetera(
        usuario_id=u.id, nombre="Efectivo Pesos", moneda=Moneda.ARS, es_efectivo=True
    )
    b2 = Billetera(
        usuario_id=u.id, nombre="Efectivo Dólares", moneda=Moneda.USD, es_efectivo=True
    )
    db_sqlite.add_all([b1, b2])
    db_sqlite.commit()
    db_sqlite.refresh(b1)
    db_sqlite.refresh(b2)

    assert b1.contenedor_id == b2.contenedor_id
    conts = (
        db_sqlite.execute(select(Contenedor).where(Contenedor.usuario_id == u.id))
        .scalars()
        .all()
    )
    assert len(conts) == 1
    assert conts[0].es_efectivo is True
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk6_sincronizacion_es_inversion_y_tipo_cuenta(db_sqlite: Session):
    """HK.6: es_inversion y tipo_cuenta se siguen mutuamente y actualizan principal."""
    u = _nuevo_usuario(db_sqlite, "hk6")
    b_inv = Billetera(
        usuario_id=u.id,
        nombre="IOL",
        moneda=Moneda.ARS,
        entidad_id="iol",
        es_inversion=True,
    )
    db_sqlite.add(b_inv)
    db_sqlite.commit()
    db_sqlite.refresh(b_inv)
    assert b_inv.tipo_cuenta == TipoCuenta.INVERSION
    assert b_inv.principal_de_moneda is False

    # Pasar es_inversion a False -> dia_a_dia y principal
    b_inv.es_inversion = False
    db_sqlite.commit()
    db_sqlite.refresh(b_inv)
    assert b_inv.tipo_cuenta == TipoCuenta.DIA_A_DIA
    assert b_inv.principal_de_moneda is True

    # Agregar otra cuenta en el mismo contenedor y pasar la primera a tipo INVERSION
    b_otra = Billetera(
        usuario_id=u.id,
        nombre="IOL 2",
        moneda=Moneda.ARS,
        entidad_id="iol",
        es_inversion=False,
    )
    db_sqlite.add(b_otra)
    db_sqlite.commit()
    db_sqlite.refresh(b_inv)
    db_sqlite.refresh(b_otra)
    assert b_inv.principal_de_moneda is True
    assert b_otra.principal_de_moneda is False

    b_inv.tipo_cuenta = TipoCuenta.INVERSION
    db_sqlite.commit()
    db_sqlite.refresh(b_inv)
    db_sqlite.refresh(b_otra)
    assert b_inv.es_inversion is True
    assert b_inv.principal_de_moneda is False
    assert b_otra.principal_de_moneda is True
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk7_archivar_y_desarchivar_principales(db_sqlite: Session):
    """HK.7: Archivar principal pasa a la otra; desarchivar no la vuelve a cambiar."""
    u = _nuevo_usuario(db_sqlite, "hk7")
    b1 = Billetera(
        usuario_id=u.id,
        nombre="Galicia 1",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        fecha_creacion=datetime(2026, 6, 1, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    b2 = Billetera(
        usuario_id=u.id,
        nombre="Galicia 2",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        fecha_creacion=datetime(2026, 6, 2, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    db_sqlite.add_all([b1, b2])
    db_sqlite.commit()
    db_sqlite.refresh(b1)
    db_sqlite.refresh(b2)
    assert b1.principal_de_moneda is True
    assert b2.principal_de_moneda is False

    # Archivar principal -> pasa a b2
    b1.estado = EstadoBilletera.ARCHIVADA
    db_sqlite.commit()
    db_sqlite.refresh(b1)
    db_sqlite.refresh(b2)
    assert b1.principal_de_moneda is False
    assert b2.principal_de_moneda is True

    # Desarchivar b1 -> b2 sigue siendo principal
    b1.estado = EstadoBilletera.ACTIVA
    db_sqlite.commit()
    db_sqlite.refresh(b1)
    db_sqlite.refresh(b2)
    assert b1.principal_de_moneda is False
    assert b2.principal_de_moneda is True

    # Contenedor de una sola cuenta: archivar -> ninguna; desarchivar -> principal
    b_sola = Billetera(usuario_id=u.id, nombre="Sola", moneda=Moneda.ARS)
    db_sqlite.add(b_sola)
    db_sqlite.commit()
    db_sqlite.refresh(b_sola)
    assert b_sola.principal_de_moneda is True

    b_sola.estado = EstadoBilletera.ARCHIVADA
    db_sqlite.commit()
    db_sqlite.refresh(b_sola)
    assert b_sola.principal_de_moneda is False
    cont_sola = db_sqlite.get(Contenedor, b_sola.contenedor_id)
    assert cont_sola is not None
    assert cont_sola.estado == "archivada"

    b_sola.estado = EstadoBilletera.ACTIVA
    db_sqlite.commit()
    db_sqlite.refresh(b_sola)
    assert b_sola.principal_de_moneda is True
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk8_renombrar_cuentas_y_contenedor(db_sqlite: Session):
    """HK.8: Contenedor de 1 cuenta copia nombre/entidad; de 2 o efectivo no cambia."""
    u = _nuevo_usuario(db_sqlite, "hk8")

    # 1 cuenta no efectivo
    b_sola = Billetera(usuario_id=u.id, nombre="Mi cuenta", moneda=Moneda.ARS)
    db_sqlite.add(b_sola)
    db_sqlite.commit()
    db_sqlite.refresh(b_sola)
    cont_sola = db_sqlite.get(Contenedor, b_sola.contenedor_id)
    assert cont_sola is not None
    assert cont_sola.nombre == "Mi cuenta"
    assert cont_sola.entidad_id is None

    b_sola.nombre = "Brubank personal"
    b_sola.entidad_id = "brubank"
    db_sqlite.commit()
    db_sqlite.refresh(cont_sola)
    assert cont_sola.nombre == "Brubank personal"
    assert cont_sola.entidad_id == "brubank"

    # 2 cuentas: cambiar nombre de una no cambia el contenedor
    b_g1 = Billetera(usuario_id=u.id, nombre="Galicia", moneda=Moneda.ARS, entidad_id="galicia")
    b_g2 = Billetera(
        usuario_id=u.id, nombre="Galicia USD", moneda=Moneda.USD, entidad_id="galicia"
    )
    db_sqlite.add_all([b_g1, b_g2])
    db_sqlite.commit()
    cont_g = db_sqlite.get(Contenedor, b_g1.contenedor_id)
    assert cont_g is not None
    nombre_orig_g = cont_g.nombre

    b_g1.nombre = "Galicia Sueldo"
    db_sqlite.commit()
    db_sqlite.refresh(cont_g)
    assert cont_g.nombre == nombre_orig_g

    # Efectivo: cambiar nombre no cambia el contenedor "Efectivo"
    b_ef = Billetera(
        usuario_id=u.id, nombre="Efectivo Pesos", moneda=Moneda.ARS, es_efectivo=True
    )
    db_sqlite.add(b_ef)
    db_sqlite.commit()
    cont_ef = db_sqlite.get(Contenedor, b_ef.contenedor_id)
    assert cont_ef is not None
    assert cont_ef.nombre == "Efectivo"

    b_ef.nombre = "Billetera física"
    db_sqlite.commit()
    db_sqlite.refresh(cont_ef)
    assert cont_ef.nombre == "Efectivo"
    assert verificar_invariantes(db_sqlite, u.id) == []


def test_hk9_puerta_nunca_toca_saldos(db_sqlite: Session):
    """HK.9: Crear, archivar, desarchivar y cambiar es_inversion no cambian saldos."""
    u = _nuevo_usuario(db_sqlite, "hk9")
    hoy = date(2026, 6, 15)
    b = Billetera(
        usuario_id=u.id,
        nombre="Santander",
        moneda=Moneda.ARS,
        entidad_id="santander",
        saldo_inicial=Decimal("125000.50"),
        saldo_actual=Decimal("125000.50"),
        fecha_saldo=date(2026, 6, 1),
        tiene_punto_partida=True,
    )
    db_sqlite.add(b)
    db_sqlite.commit()
    db_sqlite.refresh(b)

    for cambio in (
        lambda x: setattr(x, "estado", EstadoBilletera.ARCHIVADA),
        lambda x: setattr(x, "estado", EstadoBilletera.ACTIVA),
        lambda x: setattr(x, "es_inversion", True),
        lambda x: setattr(x, "es_inversion", False),
    ):
        cambio(b)
        db_sqlite.commit()
        db_sqlite.refresh(b)
        assert b.saldo_inicial == Decimal("125000.50")
        assert b.saldo_actual == Decimal("125000.50")
        teorico = conciliacion_service.calcular_saldo_teorico(
            db_sqlite, b.id, hasta=hoy
        )
        assert teorico == b.saldo_actual


def test_hk10_fabricas_testingadmin_y_demo(db_sqlite: Session, monkeypatch):
    """HK.10: CatalogoEntidades (testingadmin) y CatalogoDemo dejan cuentas en contenedores."""
    # Evitar llamadas externas/BD real para feriados y cotizaciones en SQLite
    monkeypatch.setattr(dias_habiles_svc, "_obtener_feriados_db_sync", lambda anio: [])
    dias_habiles_svc._feriados_cache.update(
        {2025: [], 2026: [], 2027: [], 2028: [], 2029: []}
    )
    mock_cot = SimpleNamespace(
        promedio=Decimal("1300.00"),
        venta=Decimal("1300.00"),
        compra=Decimal("1300.00"),
        tipo="tarjeta",
    )
    monkeypatch.setattr(
        "app.services.cobro_suscripcion_service.obtener_cotizacion_por_fecha",
        lambda db, tipo, fecha: mock_cot,
    )
    seed_categorias(db_sqlite)

    # 1. testingadmin (CatalogoEntidades)
    u_ta = _nuevo_usuario(db_sqlite, "testingadmin")
    usuario_service.crear_billeteras_efectivo_default(db_sqlite, u_ta.id)
    b_gal = Billetera(
        usuario_id=u_ta.id, nombre="Galicia", moneda=Moneda.ARS, entidad_id="galicia"
    )
    b_san = Billetera(
        usuario_id=u_ta.id, nombre="Santander", moneda=Moneda.ARS, entidad_id="santander"
    )
    db_sqlite.add_all([b_gal, b_san])
    db_sqlite.commit()
    db_sqlite.add_all(
        [
            TarjetaCredito(
                usuario_id=u_ta.id,
                billetera_id=b_gal.id,
                nombre="•••• 1506",
                red=RedTarjeta.VISA,
                dia_cierre=20,
                dia_vencimiento=5,
                limite_credito=Decimal("500000"),
                moneda=Moneda.ARS,
                estado=EstadoTarjeta.ACTIVA,
            ),
            TarjetaCredito(
                usuario_id=u_ta.id,
                billetera_id=b_gal.id,
                nombre="•••• 2745",
                red=RedTarjeta.AMEX,
                dia_cierre=20,
                dia_vencimiento=5,
                limite_credito=Decimal("500000"),
                moneda=Moneda.ARS,
                estado=EstadoTarjeta.ACTIVA,
            ),
            TarjetaCredito(
                usuario_id=u_ta.id,
                billetera_id=b_san.id,
                nombre="•••• 5077",
                red=RedTarjeta.VISA,
                dia_cierre=20,
                dia_vencimiento=5,
                limite_credito=Decimal("500000"),
                moneda=Moneda.ARS,
                estado=EstadoTarjeta.ACTIVA,
            ),
        ]
    )
    db_sqlite.commit()

    CatalogoEntidades(db_sqlite, u_ta)
    conts_ta = (
        db_sqlite.execute(select(Contenedor).where(Contenedor.usuario_id == u_ta.id))
        .scalars()
        .all()
    )
    assert len(conts_ta) == 4
    por_nom_ta = {c.nombre: len(c.cuentas) for c in conts_ta}
    assert por_nom_ta == {
        "Efectivo": 2,
        "Galicia": 1,
        "Santander": 1,
        "Ahorro con rendimiento": 1,
    }
    assert verificar_invariantes(db_sqlite, u_ta.id) == []

    # 2. Demo (CatalogoDemo)
    u_demo = _nuevo_usuario(db_sqlite, "demo")
    CatalogoDemo(db_sqlite, u_demo)
    db_sqlite.commit()
    conts_demo = (
        db_sqlite.execute(select(Contenedor).where(Contenedor.usuario_id == u_demo.id))
        .scalars()
        .all()
    )
    assert len(conts_demo) == 4
    por_nom_demo = {c.nombre: len(c.cuentas) for c in conts_demo}
    assert por_nom_demo == {
        "Galicia": 1,
        "Mercado Pago": 1,
        "Efectivo": 2,
        "Balanz": 1,
    }
    assert verificar_invariantes(db_sqlite, u_demo.id) == []


def test_hk11_verificar_invariantes_detecta_doble_principal(db_sqlite: Session):
    """HK.11: verificar_invariantes da [] sano y reporta dos principales en misma moneda."""
    u = _nuevo_usuario(db_sqlite, "hk11")
    b1 = Billetera(usuario_id=u.id, nombre="Galicia 1", moneda=Moneda.ARS, entidad_id="galicia")
    b2 = Billetera(usuario_id=u.id, nombre="Galicia 2", moneda=Moneda.ARS, entidad_id="galicia")
    db_sqlite.add_all([b1, b2])
    db_sqlite.commit()
    assert verificar_invariantes(db_sqlite, u.id) == []

    # Plantar dos principales directo por SQL (esquivando la puerta única)
    db_sqlite.execute(
        text(
            "UPDATE billeteras SET principal_de_moneda = 1 "
            "WHERE contenedor_id = :cid"
        ),
        {"cid": b1.contenedor_id.hex},
    )
    db_sqlite.commit()
    db_sqlite.expire_all()

    errores = verificar_invariantes(db_sqlite, u.id)
    assert len(errores) >= 1
    assert any("2 cuentas principales en ARS" in e for e in errores)
