# -*- coding: utf-8 -*-
"""
tests/test_k2c_avisos_presupuestos.py — Pruebas Parte N (decisión 1A).
Cubre NP.1 a NP.6 con fechas fijas sobre SQLite en memoria.
"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
import uuid
from uuid import uuid4

from alembic.config import Config as AlembicConfig
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.presupuesto import (
    PeriodoPresupuestoTipo,
    RenovacionPresupuesto,
)
from app.models.subcategoria import Subcategoria
from app.models.transaccion import MetodoPago, OrigenTransaccion, TipoTransaccion
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.routers.notificaciones import router as notif_router
from app.schemas.presupuesto import PresupuestoCategoriaInput, PresupuestoCreate
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    email_service,
    notificacion_email_service,
    notificacion_service,
    presupuesto_service,
    transaccion_service,
)
from app.utils.fecha import TZ_ARGENTINA
from tests.reloj import fijar_hoy

HOY = date(2026, 11, 15)
AHORA_AR = datetime.combine(HOY, time(14, 0), tzinfo=TZ_ARGENTINA)


@pytest.fixture(autouse=True)
def sqlite_compat(monkeypatch):
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_proc = types.Uuid.bind_processor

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

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_proc)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocalTest = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocalTest()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _crear_entorno(
    db: Session, suffix: str = "1"
) -> tuple[Usuario, Billetera, Categoria, Subcategoria]:
    u = Usuario(
        id=uuid4(),
        email=f"k2c_presu_{suffix}@test.com",
        nombre="Test",
        apellido="K2C",
        telefono=f"+549115555{suffix.zfill(4)}",
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=AHORA_AR,
    )
    db.add(u)
    db.flush()

    b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("500000"),
        saldo_actual=Decimal("500000"),
        es_principal=True,
        estado=EstadoBilletera.ACTIVA,
    )
    cat = Categoria(
        id=uuid4(),
        nombre=f"Alimentacion_{suffix}",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    db.add_all([b, cat])
    db.flush()
    sub = Subcategoria(id=uuid4(), categoria_id=cat.id, nombre="Supermercado")
    db.add(sub)
    db.commit()
    return u, b, cat, sub


def _crear_egreso(
    db: Session,
    u: Usuario,
    b: Billetera,
    cat: Categoria,
    sub: Subcategoria,
    monto: Decimal,
    desc: str,
) -> None:
    transaccion_service.crear_transaccion(
        db=db,
        usuario_id=u.id,
        data=TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=monto,
            moneda=Moneda.ARS,
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            billetera_id=b.id,
            fecha=HOY,
            descripcion=desc,
            metodo_pago=MetodoPago.DEBITO,
            origen=OrigenTransaccion.MANUAL,
        ),
    )


def _espiar_envios(monkeypatch) -> tuple[list, list]:
    llamadas_wpp: list = []
    llamadas_mail: list = []
    monkeypatch.setattr(
        presupuesto_service,
        "enviar_whatsapp_template",
        lambda *a, **kw: llamadas_wpp.append(("tpl", a, kw)) or True,
    )
    monkeypatch.setattr(
        presupuesto_service,
        "enviar_whatsapp",
        lambda *a, **kw: llamadas_wpp.append(("txt", a, kw)) or True,
    )
    monkeypatch.setattr(
        email_service,
        "_enviar_email",
        lambda *a, **kw: llamadas_mail.append((a, kw)) or True,
    )
    monkeypatch.setattr(
        notificacion_email_service,
        "enviar_email_notificacion",
        lambda *a, **kw: llamadas_mail.append((a, kw)) or True,
    )
    monkeypatch.setattr(
        presupuesto_service,
        "puede_salir_por_whatsapp",
        lambda _n: True,
    )
    return llamadas_wpp, llamadas_mail


def test_np1_presupuestos_activo_false_no_notifica_ni_envia(db: Session, monkeypatch):
    """NP.1: con presupuestos_activo False, llevar [80, 100] de 70% a 120% da 0 envíos."""
    fijar_hoy(monkeypatch, HOY)
    llamadas_wpp, llamadas_mail = _espiar_envios(monkeypatch)
    u, b, cat, sub = _crear_entorno(db, "np1")

    cfg = notificacion_service.obtener_configuracion(db, u.id)
    cfg.presupuestos_activo = False
    cfg.presupuesto_umbral_1_web = True
    cfg.presupuesto_umbral_1_whatsapp = True
    cfg.presupuesto_umbral_2_web = True
    cfg.presupuesto_umbral_2_whatsapp = True
    db.commit()

    presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Super",
            monto=Decimal("10000"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[PresupuestoCategoriaInput(categoria_id=cat.id, subcategoria_id=sub.id)],
            alertas_porcentajes=[80, 100],
        ),
    )

    # 70% inicial, luego 85% (supera 80%) y finalmente 120% (supera 100%)
    _crear_egreso(db, u, b, cat, sub, Decimal("7000"), "Compra 70%")
    _crear_egreso(db, u, b, cat, sub, Decimal("1500"), "Compra 85%")
    _crear_egreso(db, u, b, cat, sub, Decimal("3500"), "Compra 120%")

    notifs = (
        db.query(Notificacion)
        .filter(
            Notificacion.usuario_id == u.id,
            Notificacion.tipo.in_(
                [TipoNotificacion.PRESUPUESTO_LIMITE, TipoNotificacion.PRESUPUESTO_AGOTADO]
            ),
        )
        .all()
    )
    assert notifs == []
    assert len(llamadas_wpp) == 0
    assert len(llamadas_mail) == 0


def test_np2_presupuestos_activo_true_crea_80_y_100(db: Session, monkeypatch):
    """NP.2: con presupuestos_activo True, el mismo flujo crea avisos de 80% y 100%."""
    fijar_hoy(monkeypatch, HOY)
    _espiar_envios(monkeypatch)
    u, b, cat, sub = _crear_entorno(db, "np2")

    cfg = notificacion_service.obtener_configuracion(db, u.id)
    cfg.presupuestos_activo = True
    cfg.presupuesto_umbral_1_web = True
    cfg.presupuesto_umbral_2_web = True
    db.commit()

    presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Super",
            monto=Decimal("10000"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[PresupuestoCategoriaInput(categoria_id=cat.id, subcategoria_id=sub.id)],
            alertas_porcentajes=[80, 100],
        ),
    )

    _crear_egreso(db, u, b, cat, sub, Decimal("7000"), "Compra 70%")
    _crear_egreso(db, u, b, cat, sub, Decimal("1500"), "Compra 85%")
    _crear_egreso(db, u, b, cat, sub, Decimal("3500"), "Compra 120%")

    notifs = (
        db.query(Notificacion)
        .filter(
            Notificacion.usuario_id == u.id,
            Notificacion.tipo.in_(
                [TipoNotificacion.PRESUPUESTO_LIMITE, TipoNotificacion.PRESUPUESTO_AGOTADO]
            ),
        )
        .order_by(Notificacion.created_at.asc())
        .all()
    )
    tipos = [n.tipo for n in notifs]
    assert tipos == [
        TipoNotificacion.PRESUPUESTO_LIMITE,
        TipoNotificacion.PRESUPUESTO_AGOTADO,
    ]


def test_np3_apagar_y_prender_no_cambia_alertas_porcentajes(db: Session, monkeypatch):
    """NP.3: apagar y volver a prender presupuestos_activo conserva alertas_porcentajes."""
    fijar_hoy(monkeypatch, HOY)
    u, _b, cat, sub = _crear_entorno(db, "np3")

    p = presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Personalizado",
            monto=Decimal("20000"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[PresupuestoCategoriaInput(categoria_id=cat.id, subcategoria_id=sub.id)],
            alertas_porcentajes=[60, 85, 100],
        ),
    )

    notificacion_service.actualizar_configuracion(db, u.id, {"presupuestos_activo": False})
    db.refresh(p)
    assert p.alertas_porcentajes == [60, 85, 100]

    notificacion_service.actualizar_configuracion(db, u.id, {"presupuestos_activo": True})
    db.refresh(p)
    assert p.alertas_porcentajes == [60, 85, 100]


def test_np4_crear_sin_alertas_da_umbral_y_100_aunque_viejo_false(db: Session, monkeypatch):
    """NP.4: crear sin alertas con umbral_1=70 da [70, 100] aunque campo viejo sea False."""
    fijar_hoy(monkeypatch, HOY)
    u, _b, cat, sub = _crear_entorno(db, "np4")

    cfg = notificacion_service.obtener_configuracion(db, u.id)
    cfg.presupuesto_umbral_1 = 70
    cfg.presupuesto_umbral_1_activo = False
    db.commit()

    p = presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Default 70",
            monto=Decimal("15000"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[PresupuestoCategoriaInput(categoria_id=cat.id, subcategoria_id=sub.id)],
        ),
    )
    assert p.alertas_porcentajes == [70, 100]
    assert presupuesto_service.alertas_por_defecto_usuario(db, u.id) == [70, 100]


def test_np5_migracion_presupuestos_activo_upgrade_y_downgrade():
    """NP.5: d9e0f1a2b3c4 deja presupuestos_activo=True en todas las filas y downgrade la borra."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE configuracion_notificaciones ("
                    "id INTEGER PRIMARY KEY, "
                    "cuota_vence_web BOOLEAN NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO configuracion_notificaciones (id, cuota_vence_web) "
                    "VALUES (1, 0), (2, 1)"
                )
            )

        ini_path = Path(__file__).resolve().parents[1] / "alembic.ini"
        alembic_cfg = AlembicConfig(str(ini_path))
        alembic_cfg.set_main_option(
            "script_location", str(ini_path.parent / "alembic")
        )
        script = ScriptDirectory.from_config(alembic_cfg)
        rev = script.get_revision("d9e0f1a2b3c4")
        assert rev is not None

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.upgrade()

            cols_up = {
                c["name"]
                for c in inspect(conn).get_columns("configuracion_notificaciones")
            }
            assert "presupuestos_activo" in cols_up
            filas = dict(
                conn.execute(
                    text(
                        "SELECT id, presupuestos_activo "
                        "FROM configuracion_notificaciones ORDER BY id"
                    )
                ).fetchall()
            )
            assert bool(filas[1]) is True
            assert bool(filas[2]) is True

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.downgrade()

            cols_down = {
                c["name"]
                for c in inspect(conn).get_columns("configuracion_notificaciones")
            }
            assert "presupuestos_activo" not in cols_down
    finally:
        engine.dispose()


def test_np6_api_get_y_put_presupuestos_activo(db: Session):
    """NP.6: GET y PUT /notificaciones/configuracion leen y guardan presupuestos_activo."""
    u, _b, _cat, _sub = _crear_entorno(db, "np6")

    app = FastAPI()
    app.include_router(notif_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: u

    client = TestClient(app)

    r1 = client.get("/notificaciones/configuracion")
    assert r1.status_code == 200
    assert r1.json()["presupuestos_activo"] is True

    r2 = client.put(
        "/notificaciones/configuracion",
        json={"presupuestos_activo": False},
    )
    assert r2.status_code == 200
    assert r2.json()["presupuestos_activo"] is False

    r3 = client.get("/notificaciones/configuracion")
    assert r3.status_code == 200
    assert r3.json()["presupuestos_activo"] is False

    r4 = client.put(
        "/notificaciones/configuracion",
        json={"presupuestos_activo": True},
    )
    assert r4.status_code == 200
    assert r4.json()["presupuestos_activo"] is True
