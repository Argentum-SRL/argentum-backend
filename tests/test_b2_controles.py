"""Tests parte H (fase_b2_numeros_bien): borrar controles sin perder movimientos."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import random
import sqlite3
import uuid

from alembic.config import Config as AlembicConfig
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app
from app.models.ajuste_saldo import AjusteSaldo
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, TipoCategoria
from app.models.transaccion import MetodoPago, TipoTransaccion
from app.models.usuario import AuthProvider, Moneda, Usuario
from app.schemas.transaccion import TransaccionCreate, TransaccionUpdate
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    ajuste_saldo_service,
    conciliacion_service,
    rendimiento_billetera_service,
    saldo_billetera_service,
    transaccion_service,
    transferencia_service,
)
from app.utils.fecha import TZ_ARGENTINA


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
    """Compatibilidad de JSONB y UUID de PostgreSQL sobre SQLite en memoria."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_processor = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        proc = orig_uuid_processor(self, dialect)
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

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    sqlite3.register_adapter(date, lambda d: d.isoformat())

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


_PLANTILLA_SQLITE: sqlite3.Connection | None = None


def _obtener_plantilla_sqlite() -> sqlite3.Connection:
    """Crea una sola vez el esquema SQLite en memoria para clonarlo rápido con backup."""
    global _PLANTILLA_SQLITE
    if _PLANTILLA_SQLITE is None:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        eng = create_engine(
            "sqlite://",
            creator=lambda: conn,
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=eng)
        _PLANTILLA_SQLITE = conn
    return _PLANTILLA_SQLITE


def _crear_sesion_sqlite():
    plantilla = _obtener_plantilla_sqlite()
    nueva_conn = sqlite3.connect(":memory:", check_same_thread=False)
    plantilla.backup(nueva_conn)
    engine = create_engine(
        "sqlite://",
        creator=lambda: nueva_conn,
        poolclass=StaticPool,
    )
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionLocal


@pytest.fixture()
def db_session():
    engine, SessionLocal = _crear_sesion_sqlite()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _fijar_hoy(monkeypatch, caja_hoy: list[date]):
    """Monkeypatchea hoy_argentina en todos los servicios de saldo involucrados."""
    fn = lambda: caja_hoy[0]
    monkeypatch.setattr(transaccion_service, "hoy_argentina", fn)
    monkeypatch.setattr(ajuste_saldo_service, "hoy_argentina", fn)
    monkeypatch.setattr(saldo_billetera_service, "hoy_argentina", fn)
    monkeypatch.setattr(rendimiento_billetera_service, "hoy_argentina", fn)
    monkeypatch.setattr(conciliacion_service, "hoy_argentina", fn)


def _crear_usuario_y_categorias(db: Session, sufijo: str = "1"):
    u = Usuario(
        email=f"b2_ctrl_{sufijo}@test.com",
        nombre="Test B2",
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
    )
    db.add(u)
    db.flush()
    cat_eg = Categoria(nombre="Gastos", tipo=TipoCategoria.EGRESO)
    cat_in = Categoria(nombre="Ingresos", tipo=TipoCategoria.INGRESO)
    db.add_all([cat_eg, cat_in])
    db.flush()
    return u, cat_eg, cat_in


def _crear_billetera(
    db: Session,
    usuario_id: uuid.UUID,
    nombre: str = "Galicia",
    saldo_inicial: Decimal = Decimal("120000.00"),
    fecha_saldo: date = date(2026, 11, 1),
    tiene_punto_partida: bool = True,
    moneda: Moneda = Moneda.ARS,
) -> Billetera:
    b = Billetera(
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo_inicial,
        saldo_actual=saldo_inicial,
        estado=EstadoBilletera.ACTIVA,
        fecha_saldo=fecha_saldo if tiene_punto_partida else None,
        tiene_punto_partida=tiene_punto_partida,
        fecha_creacion=datetime(
            fecha_saldo.year, fecha_saldo.month, fecha_saldo.day,
            12, 0, tzinfo=timezone.utc,
        ),
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def _gasto(
    db: Session,
    u_id: uuid.UUID,
    b_id: uuid.UUID,
    cat_id: uuid.UUID,
    monto: Decimal,
    fecha: date,
    desc: str = "Gasto",
):
    return transaccion_service.crear_transaccion(
        db,
        u_id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=monto,
            moneda=Moneda.ARS,
            descripcion=desc,
            fecha=fecha,
            billetera_id=b_id,
            categoria_id=cat_id,
            metodo_pago=MetodoPago.DEBITO,
        ),
    )


def _ingreso(
    db: Session,
    u_id: uuid.UUID,
    b_id: uuid.UUID,
    cat_id: uuid.UUID,
    monto: Decimal,
    fecha: date,
    desc: str = "Ingreso",
):
    return transaccion_service.crear_transaccion(
        db,
        u_id,
        TransaccionCreate(
            tipo=TipoTransaccion.INGRESO,
            monto=monto,
            moneda=Moneda.ARS,
            descripcion=desc,
            fecha=fecha,
            billetera_id=b_id,
            categoria_id=cat_id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
        ),
    )


def _assert_teorico(db: Session, b: Billetera, hoy: date):
    db.refresh(b)
    teorico = conciliacion_service.calcular_saldo_teorico(db, b.id, hasta=hoy)
    assert teorico == b.saldo_actual, (
        f"Teórico {teorico} != saldo_actual {b.saldo_actual} en {hoy}"
    )


def test_cs1_ejemplo_galicia_completo(db_session: Session, monkeypatch):
    """CS.1: Ejemplo Galicia completo con controles A y B y 3 cargas tardías."""
    hoy = [date(2026, 11, 1)]
    _fijar_hoy(monkeypatch, hoy)
    u, cat_eg, _ = _crear_usuario_y_categorias(db_session, "cs1")
    b = _crear_billetera(
        db_session, u.id, "Galicia", Decimal("120000.00"), date(2026, 11, 1)
    )

    # 05/11: gasto $20.000 -> saldo 100.000
    hoy[0] = date(2026, 11, 5)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("20000.00"), hoy[0])
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("100000.00")
    assert b.saldo_inicial == Decimal("120000.00")
    assert b.fecha_ultimo_control is None

    # 10/11: control A a $100.000 (diferencia 0)
    hoy[0] = date(2026, 11, 10)
    ctrl_a = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("100000.00")
    )
    _assert_teorico(db_session, b, hoy[0])
    assert ctrl_a.monto == Decimal("0.00")
    assert b.fecha_ultimo_control == date(2026, 11, 10)

    # 12/11: gasto $10.000 -> saldo 90.000
    hoy[0] = date(2026, 11, 12)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("10000.00"), hoy[0])
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("90000.00")

    # 20/11: control B a $80.000 (diferencia -10.000)
    hoy[0] = date(2026, 11, 20)
    ctrl_b = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("80000.00")
    )
    _assert_teorico(db_session, b, hoy[0])
    assert ctrl_b.monto == Decimal("-10000.00")
    assert b.saldo_actual == Decimal("80000.00")
    assert b.fecha_ultimo_control == date(2026, 11, 20)

    # 22/11: carga gasto $5.000 (15/11), $3.000 (08/11) y $1.000 (25/10)
    hoy[0] = date(2026, 11, 22)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("5000.00"), date(2026, 11, 15))
    _assert_teorico(db_session, b, hoy[0])
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("3000.00"), date(2026, 11, 8))
    _assert_teorico(db_session, b, hoy[0])
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("1000.00"), date(2026, 10, 25))
    _assert_teorico(db_session, b, hoy[0])

    db_session.refresh(ctrl_a)
    db_session.refresh(ctrl_b)
    assert b.saldo_actual == Decimal("80000.00")
    assert b.saldo_inicial == Decimal("129000.00")
    assert ctrl_b.absorbido == Decimal("-5000.00")
    assert ctrl_a.absorbido == Decimal("-3000.00")

    # Borrar A mientras existe B -> 409 y nada cambia
    with pytest.raises(HTTPException) as exc:
        ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl_a.id, b.id)
    assert exc.value.status_code == 409
    assert exc.value.detail == "Primero borrá los controles más nuevos."
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("80000.00")
    assert b.saldo_inicial == Decimal("129000.00")
    assert db_session.get(AjusteSaldo, ctrl_a.id) is not None

    # Borrar B -> saldo_actual 85.000, saldo_inicial 124.000, fecha_ultimo_control 10/11
    ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl_b.id, b.id)
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("85000.00")
    assert b.saldo_inicial == Decimal("124000.00")
    assert b.fecha_ultimo_control == date(2026, 11, 10)

    # Borrar A -> saldo_actual 82.000, saldo_inicial 121.000, fecha_ultimo_control None
    ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl_a.id, b.id)
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("82000.00")
    assert b.saldo_inicial == Decimal("121000.00")
    assert b.fecha_ultimo_control is None


def test_cs2_movimiento_misma_fecha_que_control(db_session: Session, monkeypatch):
    """CS.2: Movimiento con misma fecha que el control mueve saldo_actual y no absorbido."""
    hoy = [date(2026, 11, 10)]
    _fijar_hoy(monkeypatch, hoy)
    u, cat_eg, _ = _crear_usuario_y_categorias(db_session, "cs2")
    b = _crear_billetera(
        db_session, u.id, "MP", Decimal("50000.00"), date(2026, 11, 1)
    )

    ctrl = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("45000.00")
    )
    hoy[0] = date(2026, 11, 12)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("4000.00"), date(2026, 11, 10))
    db_session.refresh(ctrl)
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("41000.00")
    assert ctrl.absorbido == Decimal("0.00")


def test_cs3_editar_gasto_anterior_despues_del_control(db_session: Session, monkeypatch):
    """
    CS.3: Editar después de B el monto de un gasto del 14/11 (4.000 -> 6.000) y borrar B.

    Cálculo a mano:
    - Inicio 01/11: saldo_inicial = 100.000, saldo_actual = 100.000.
    - 14/11 gasto 4.000 -> saldo_actual = 96.000, saldo_inicial = 100.000.
    - 20/11 control B a 80.000 -> B.monto = -16.000, saldo_actual = 80.000.
    - 22/11 editar gasto del 14/11 a 6.000:
      revierte +4.000 y aplica -6.000 en 14/11 (< 20/11) -> neto -2.000 en B.absorbido,
      saldo_inicial = 100.000 - (-2.000) = 102.000, saldo_actual sigue 80.000.
    - Borrar B: saldo_actual = 80.000 - (-16.000) + (-2.000) = 94.000,
      saldo_inicial = 102.000 + (-2.000) = 100.000.
    - Mundo sin B: 100.000 - 6.000 = 94.000, saldo_inicial = 100.000.
    """
    hoy = [date(2026, 11, 14)]
    _fijar_hoy(monkeypatch, hoy)
    u, cat_eg, _ = _crear_usuario_y_categorias(db_session, "cs3")
    b = _crear_billetera(
        db_session, u.id, "BBVA", Decimal("100000.00"), date(2026, 11, 1)
    )

    tx = _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("4000.00"), date(2026, 11, 14))
    hoy[0] = date(2026, 11, 20)
    ctrl_b = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("80000.00")
    )

    hoy[0] = date(2026, 11, 22)
    transaccion_service.actualizar_transaccion(
        db_session, u.id, tx.id, TransaccionUpdate(monto=Decimal("6000.00"))
    )
    db_session.refresh(ctrl_b)
    _assert_teorico(db_session, b, hoy[0])
    assert ctrl_b.absorbido == Decimal("-2000.00")
    assert b.saldo_actual == Decimal("80000.00")
    assert b.saldo_inicial == Decimal("102000.00")

    ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl_b.id, b.id)
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("94000.00")
    assert b.saldo_inicial == Decimal("100000.00")


def test_cs4_billetera_sin_punto_de_partida(db_session: Session, monkeypatch):
    """CS.4: Sin punto de partida propio, gasto previo pasa a saldo_actual al borrar."""
    hoy = [date(2026, 11, 10)]
    _fijar_hoy(monkeypatch, hoy)
    u, cat_eg, _ = _crear_usuario_y_categorias(db_session, "cs4")
    b = _crear_billetera(
        db_session,
        u.id,
        "Efectivo",
        Decimal("0.00"),
        date(2026, 11, 1),
        tiene_punto_partida=False,
    )

    ctrl = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("50000.00")
    )
    hoy[0] = date(2026, 11, 12)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("7000.00"), date(2026, 10, 15))
    db_session.refresh(ctrl)
    _assert_teorico(db_session, b, hoy[0])
    assert ctrl.absorbido == Decimal("-7000.00")
    assert b.saldo_actual == Decimal("50000.00")
    assert b.saldo_inicial == Decimal("7000.00")

    ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl.id, b.id)
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("-7000.00")
    assert b.saldo_inicial == Decimal("0.00")


def test_cs5_transferencia_y_rendimiento_anteriores_al_control(
    db_session: Session, monkeypatch
):
    """CS.5: Transferencia y rendimiento anteriores al control se anotan y vuelven al borrarlo."""
    hoy = [date(2026, 11, 20)]
    _fijar_hoy(monkeypatch, hoy)
    u, _, _ = _crear_usuario_y_categorias(db_session, "cs5")
    b_ori = _crear_billetera(
        db_session, u.id, "Origen", Decimal("100000.00"), date(2026, 11, 1)
    )
    b_des = _crear_billetera(
        db_session, u.id, "Destino", Decimal("50000.00"), date(2026, 11, 1)
    )

    # Control solo en Destino el 20/11 (diferencia 0)
    ctrl_des = ajuste_saldo_service.registrar_control(
        db_session, u.id, b_des.id, Decimal("50000.00")
    )

    # 22/11: transferencia de $12.000 con fecha 15/11 (antes del control de Destino)
    # y rendimiento de $1.500 en Destino con fecha 16/11.
    hoy[0] = date(2026, 11, 22)
    transferencia_service.crear_transferencia(
        db_session,
        u.id,
        TransferenciaInternaCreate(
            billetera_origen_id=b_ori.id,
            billetera_destino_id=b_des.id,
            monto=Decimal("12000.00"),
            moneda=Moneda.ARS,
            fecha=date(2026, 11, 15),
        ),
    )
    rendimiento_billetera_service.confirmar_rendimiento(
        db_session,
        u.id,
        b_des.id,
        monto=Decimal("1500.00"),
        fecha=datetime(2026, 11, 16, 15, 0, tzinfo=TZ_ARGENTINA),
    )

    db_session.refresh(ctrl_des)
    _assert_teorico(db_session, b_ori, hoy[0])
    _assert_teorico(db_session, b_des, hoy[0])
    assert b_ori.saldo_actual == Decimal("88000.00")
    assert b_des.saldo_actual == Decimal("50000.00")
    assert ctrl_des.absorbido == Decimal("13500.00")

    ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl_des.id, b_des.id)
    _assert_teorico(db_session, b_des, hoy[0])
    assert b_des.saldo_actual == Decimal("63500.00")
    assert b_des.saldo_inicial == Decimal("50000.00")


def test_cs6_dos_controles_el_mismo_dia(db_session: Session, monkeypatch):
    """CS.6: Dos controles el mismo día; gasto anterior queda en el primero."""
    hoy = [date(2026, 11, 20)]
    _fijar_hoy(monkeypatch, hoy)
    u, cat_eg, _ = _crear_usuario_y_categorias(db_session, "cs6")
    b = _crear_billetera(
        db_session, u.id, "Santander", Decimal("100000.00"), date(2026, 11, 1)
    )

    ctrl_1 = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("90000.00")
    )
    ctrl_2 = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("85000.00")
    )
    assert ctrl_2.fecha_creacion > ctrl_1.fecha_creacion

    hoy[0] = date(2026, 11, 21)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("2500.00"), date(2026, 11, 15))
    db_session.refresh(ctrl_1)
    db_session.refresh(ctrl_2)
    assert ctrl_1.absorbido == Decimal("-2500.00")
    assert ctrl_2.absorbido == Decimal("0.00")

    # Borrar el más nuevo (ctrl_2) revierte solo su -5.000 sin mover el gasto de 2.500
    ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl_2.id, b.id)
    _assert_teorico(db_session, b, hoy[0])
    assert b.saldo_actual == Decimal("90000.00")
    assert b.saldo_inicial == Decimal("102500.00")


def test_cs7_vista_previa_sin_escribir(db_session: Session, monkeypatch):
    """CS.7: previsualizar_borrado coincide con DELETE real y no modifica la base."""
    hoy = [date(2026, 11, 5)]
    _fijar_hoy(monkeypatch, hoy)
    u, cat_eg, _ = _crear_usuario_y_categorias(db_session, "cs7")
    b = _crear_billetera(
        db_session, u.id, "Galicia", Decimal("120000.00"), date(2026, 11, 1)
    )
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("20000.00"), date(2026, 11, 5))
    hoy[0] = date(2026, 11, 10)
    ctrl_a = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("100000.00")
    )
    hoy[0] = date(2026, 11, 12)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("10000.00"), date(2026, 11, 12))
    hoy[0] = date(2026, 11, 20)
    ctrl_b = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("80000.00")
    )
    hoy[0] = date(2026, 11, 22)
    _gasto(db_session, u.id, b.id, cat_eg.id, Decimal("5000.00"), date(2026, 11, 15))

    cant_antes = db_session.execute(
        select(func.count(AjusteSaldo.id))
    ).scalar_one()
    sa_antes, si_antes = b.saldo_actual, b.saldo_inicial

    prev_a = ajuste_saldo_service.previsualizar_borrado(
        db_session, u.id, b.id, ctrl_a.id
    )
    assert prev_a == {
        "saldo_hoy": Decimal("80000.00"),
        "saldo_despues": Decimal("80000.00"),
        "se_puede_borrar": False,
    }

    prev_b = ajuste_saldo_service.previsualizar_borrado(
        db_session, u.id, b.id, ctrl_b.id
    )
    assert prev_b == {
        "saldo_hoy": Decimal("80000.00"),
        "saldo_despues": Decimal("85000.00"),
        "se_puede_borrar": True,
    }

    db_session.refresh(b)
    cant_despues = db_session.execute(
        select(func.count(AjusteSaldo.id))
    ).scalar_one()
    assert cant_despues == cant_antes
    assert b.saldo_actual == sa_antes
    assert b.saldo_inicial == si_antes

    ajuste_saldo_service.eliminar_ajuste(db_session, u.id, ctrl_b.id, b.id)
    db_session.refresh(b)
    assert b.saldo_actual == prev_b["saldo_despues"]


def test_cs8_rutas_borrado_y_listado(db_session: Session, monkeypatch):
    """CS.8: GET /borrado 200 y 404 ajeno; DELETE viejo 409 exacto; GET /ajustes se_puede_borrar."""
    hoy = [date(2026, 11, 10)]
    _fijar_hoy(monkeypatch, hoy)
    u, _, _ = _crear_usuario_y_categorias(db_session, "cs8a")
    otro, _, _ = _crear_usuario_y_categorias(db_session, "cs8b")
    b = _crear_billetera(
        db_session, u.id, "Brubank", Decimal("50000.00"), date(2026, 11, 1)
    )
    ctrl_a = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("48000.00")
    )
    hoy[0] = date(2026, 11, 15)
    ctrl_b = ajuste_saldo_service.registrar_control(
        db_session, u.id, b.id, Decimal("45000.00")
    )

    prev_db = app.dependency_overrides.get(get_db)
    prev_user = app.dependency_overrides.get(get_current_user)
    usuario_activo = [u]

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: usuario_activo[0]

    try:
        client = TestClient(app)

        # GET /borrado 200 para el último
        r_prev = client.get(f"/billeteras/{b.id}/ajustes/{ctrl_b.id}/borrado")
        assert r_prev.status_code == 200
        body = r_prev.json()
        assert body["se_puede_borrar"] is True
        assert Decimal(str(body["saldo_hoy"])) == Decimal("45000.00")
        assert Decimal(str(body["saldo_despues"])) == Decimal("48000.00")

        # GET /borrado 404 con otro usuario
        usuario_activo[0] = otro
        r_404 = client.get(f"/billeteras/{b.id}/ajustes/{ctrl_b.id}/borrado")
        assert r_404.status_code == 404
        assert r_404.json()["error"]["message"] == (
            "No se encontró ese control de saldo."
        )

        # DELETE del control viejo -> 409 exacto
        usuario_activo[0] = u
        r_409 = client.delete(f"/billeteras/{b.id}/ajustes/{ctrl_a.id}")
        assert r_409.status_code == 409
        assert r_409.json() == {
            "success": False,
            "error": {
                "code": "CONFLICT",
                "message": "Primero borrá los controles más nuevos.",
            },
        }

        # GET /ajustes trae se_puede_borrar True solo en el último y no expone absorbido
        r_list = client.get(f"/billeteras/{b.id}/ajustes")
        assert r_list.status_code == 200
        ajustes = r_list.json()["ajustes"]
        assert len(ajustes) == 2
        por_id = {item["id"]: item for item in ajustes}
        assert por_id[str(ctrl_b.id)]["se_puede_borrar"] is True
        assert por_id[str(ctrl_a.id)]["se_puede_borrar"] is False
        assert "absorbido" not in por_id[str(ctrl_b.id)]
        assert "absorbido" not in por_id[str(ctrl_a.id)]
    finally:
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = prev_user


def _ejecutar_operacion_oraculo(
    db: Session,
    u_id: uuid.UUID,
    billeteras: list[Billetera],
    cat_eg_id: uuid.UUID,
    cat_in_id: uuid.UUID,
    tx_map: dict[int, uuid.UUID],
    ctrl_map: dict[int, uuid.UUID],
    op: dict,
    caja_hoy: list[date],
):
    caja_hoy[0] = op["hoy"]
    kind = op["kind"]
    if kind == "gasto":
        tx = _gasto(
            db, u_id, billeteras[op["w"]].id, cat_eg_id, op["monto"], op["fecha"]
        )
        tx_map[op["tx_ref"]] = tx.id
    elif kind == "ingreso":
        tx = _ingreso(
            db, u_id, billeteras[op["w"]].id, cat_in_id, op["monto"], op["fecha"]
        )
        tx_map[op["tx_ref"]] = tx.id
    elif kind == "editar":
        upd = TransaccionUpdate(monto=op["monto"], fecha=op["fecha"])
        transaccion_service.actualizar_transaccion(
            db, u_id, tx_map[op["tx_ref"]], upd
        )
    elif kind == "borrar_tx":
        transaccion_service.eliminar_transaccion(db, u_id, tx_map[op["tx_ref"]])
    elif kind == "transferencia":
        transferencia_service.crear_transferencia(
            db,
            u_id,
            TransferenciaInternaCreate(
                billetera_origen_id=billeteras[op["w_ori"]].id,
                billetera_destino_id=billeteras[op["w_des"]].id,
                monto=op["monto"],
                moneda=Moneda.ARS,
                fecha=op["fecha"],
            ),
        )
    elif kind == "rendimiento":
        f = op["fecha"]
        rendimiento_billetera_service.confirmar_rendimiento(
            db,
            u_id,
            billeteras[op["w"]].id,
            monto=op["monto"],
            fecha=datetime(f.year, f.month, f.day, 12, 0, tzinfo=TZ_ARGENTINA),
        )
    elif kind == "control":
        aj = ajuste_saldo_service.registrar_control(
            db, u_id, billeteras[op["w"]].id, op["saldo"]
        )
        ctrl_map[op["ctrl_ref"]] = aj.id
    elif kind == "borrar_control":
        ajuste_saldo_service.eliminar_ajuste(
            db, u_id, ctrl_map[op["ctrl_ref"]], billeteras[op["w"]].id
        )


def ejecutar_oraculo_cs9(
    monkeypatch,
    cantidad_secuencias: int = 500,
    semilla: int = 2026,
) -> dict:
    """Ejecuta el oráculo CS.9 y devuelve el resumen de contadores y diferencias."""
    rng = random.Random(semilla)
    total_ops = 0
    total_borrados = 0
    diferencias: list[str] = []

    for seq in range(cantidad_secuencias):
        engine, SessionLocal = _crear_sesion_sqlite()
        db = SessionLocal()
        try:
            fecha_ini = date(2026, 6, 1)
            caja_hoy = [fecha_ini]
            _fijar_hoy(monkeypatch, caja_hoy)
            u, cat_eg, cat_in = _crear_usuario_y_categorias(db, f"o_{seq}")
            saldos_ini = [
                Decimal(rng.randint(0, 200000)),
                Decimal(rng.randint(0, 200000)),
            ]
            tiene_pp = [rng.choice([True, True, False]), True]
            billeteras = [
                _crear_billetera(
                    db, u.id, "W0", saldos_ini[0], fecha_ini, tiene_pp[0]
                ),
                _crear_billetera(
                    db, u.id, "W1", saldos_ini[1], fecha_ini, tiene_pp[1]
                ),
            ]

            tx_map: dict[int, uuid.UUID] = {}
            tx_vivas: list[int] = []
            ctrl_map: dict[int, uuid.UUID] = {}
            ctrl_pila: dict[int, list[int]] = {0: [], 1: []}
            ctrls_borrados: set[int] = set()
            log_ops: list[dict] = []
            next_tx = 1
            next_ctrl = 1

            n_ops = rng.randint(15, 40)
            hoy_cur = fecha_ini
            for _ in range(n_ops):
                hoy_cur = hoy_cur + timedelta(days=rng.randint(0, 3))
                rango_min = fecha_ini - timedelta(days=10)
                dias_rango = (hoy_cur - rango_min).days

                def _rand_fecha():
                    return rango_min + timedelta(days=rng.randint(0, dias_rango))

                def _rand_monto():
                    return Decimal(rng.randint(100, 50000)) / Decimal("100")

                opciones = ["gasto", "ingreso", "transferencia", "rendimiento", "control"]
                if tx_vivas:
                    opciones.extend(["editar", "borrar_tx"])
                con_ctrl = [w for w in (0, 1) if ctrl_pila[w]]
                if con_ctrl:
                    opciones.extend(["borrar_control", "borrar_control"])

                elegida = rng.choice(opciones)
                op: dict = {"kind": elegida, "hoy": hoy_cur}
                if elegida in ("gasto", "ingreso"):
                    op["w"] = rng.choice([0, 1])
                    op["monto"] = _rand_monto()
                    op["fecha"] = _rand_fecha()
                    op["tx_ref"] = next_tx
                    tx_vivas.append(next_tx)
                    next_tx += 1
                elif elegida == "editar":
                    op["tx_ref"] = rng.choice(tx_vivas)
                    op["monto"] = _rand_monto()
                    op["fecha"] = _rand_fecha()
                elif elegida == "borrar_tx":
                    ref = rng.choice(tx_vivas)
                    tx_vivas.remove(ref)
                    op["tx_ref"] = ref
                elif elegida == "transferencia":
                    w_ori = rng.choice([0, 1])
                    op["w_ori"] = w_ori
                    op["w_des"] = 1 - w_ori
                    op["monto"] = _rand_monto()
                    op["fecha"] = _rand_fecha()
                elif elegida == "rendimiento":
                    op["w"] = rng.choice([0, 1])
                    op["monto"] = _rand_monto()
                    op["fecha"] = _rand_fecha()
                elif elegida == "control":
                    w = rng.choice([0, 1])
                    op["w"] = w
                    op["saldo"] = Decimal(rng.randint(0, 300000)) / Decimal("100")
                    op["ctrl_ref"] = next_ctrl
                    ctrl_pila[w].append(next_ctrl)
                    next_ctrl += 1
                elif elegida == "borrar_control":
                    w = rng.choice(con_ctrl)
                    ref = ctrl_pila[w].pop()
                    op["w"] = w
                    op["ctrl_ref"] = ref
                    ctrls_borrados.add(ref)

                log_ops.append(op)
                _ejecutar_operacion_oraculo(
                    db, u.id, billeteras, cat_eg.id, cat_in.id,
                    tx_map, ctrl_map, op, caja_hoy,
                )
                total_ops += 1

                for idx_w, bw in enumerate(billeteras):
                    db.refresh(bw)
                    teorico = conciliacion_service.calcular_saldo_teorico(
                        db, bw.id, hasta=hoy_cur
                    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    if teorico != bw.saldo_actual:
                        diferencias.append(
                            f"seq={seq} op={len(log_ops)} W{idx_w} "
                            f"teorico={teorico} != actual={bw.saldo_actual}"
                        )

                if elegida == "borrar_control":
                    total_borrados += 1
                    eng2, SL2 = _crear_sesion_sqlite()
                    db2 = SL2()
                    try:
                        caja2 = [fecha_ini]
                        _fijar_hoy(monkeypatch, caja2)
                        u2, ce2, ci2 = _crear_usuario_y_categorias(
                            db2, f"r_{seq}_{total_borrados}"
                        )
                        b2 = [
                            _crear_billetera(
                                db2, u2.id, "W0", saldos_ini[0], fecha_ini, tiene_pp[0]
                            ),
                            _crear_billetera(
                                db2, u2.id, "W1", saldos_ini[1], fecha_ini, tiene_pp[1]
                            ),
                        ]
                        tx2: dict[int, uuid.UUID] = {}
                        ct2: dict[int, uuid.UUID] = {}
                        for prev_op in log_ops:
                            if prev_op["kind"] == "borrar_control":
                                continue
                            if (
                                prev_op["kind"] == "control"
                                and prev_op["ctrl_ref"] in ctrls_borrados
                            ):
                                continue
                            _ejecutar_operacion_oraculo(
                                db2, u2.id, b2, ce2.id, ci2.id,
                                tx2, ct2, prev_op, caja2,
                            )
                        for idx_w in (0, 1):
                            db.refresh(billeteras[idx_w])
                            db2.refresh(b2[idx_w])
                            if (
                                billeteras[idx_w].saldo_actual != b2[idx_w].saldo_actual
                                or billeteras[idx_w].saldo_inicial
                                != b2[idx_w].saldo_inicial
                            ):
                                diferencias.append(
                                    f"seq={seq} del#{total_borrados} W{idx_w} "
                                    f"real=({billeteras[idx_w].saldo_actual},"
                                    f"{billeteras[idx_w].saldo_inicial}) "
                                    f"sin_ctrl=({b2[idx_w].saldo_actual},"
                                    f"{b2[idx_w].saldo_inicial})"
                                )
                    finally:
                        db2.close()
                        eng2.dispose()
                        _fijar_hoy(monkeypatch, caja_hoy)
        finally:
            db.close()
            engine.dispose()

    return {
        "secuencias": cantidad_secuencias,
        "operaciones": total_ops,
        "borrados_comparados": total_borrados,
        "diferencias": diferencias,
    }


def test_cs9_oraculo_500_secuencias(monkeypatch):
    """CS.9: Oráculo de 500 secuencias al azar (semilla 2026) con 0 diferencias."""
    res = ejecutar_oraculo_cs9(monkeypatch, cantidad_secuencias=500, semilla=2026)
    assert res["borrados_comparados"] > 0
    assert res["diferencias"] == [], f"Diferencias: {res['diferencias'][:5]}"


def test_cs10_migracion_absorbido_upgrade_y_downgrade():
    """CS.10: alembic heads = b8d0f2a4c6e1; upgrade/downgrade en SQLite en memoria."""
    ini_path = Path(__file__).resolve().parents[1] / "alembic.ini"
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option(
        "script_location", str(ini_path.parent / "alembic")
    )
    script = ScriptDirectory.from_config(alembic_cfg)
    assert script.get_heads() == ["c5d9e3a7f1b2"]

    rev = script.get_revision("b8d0f2a4c6e1")
    assert rev is not None
    assert rev.down_revision == "e0f1a2b3c4d5"

    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE ajustes_saldo ("
                    "id INTEGER PRIMARY KEY, "
                    "monto NUMERIC(15, 2) NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO ajustes_saldo (id, monto) "
                    "VALUES (1, -10000.00), (2, 500.00)"
                )
            )

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.upgrade()

            cols_up = {
                c["name"] for c in inspect(conn).get_columns("ajustes_saldo")
            }
            assert "absorbido" in cols_up
            filas = dict(
                conn.execute(
                    text(
                        "SELECT id, absorbido FROM ajustes_saldo ORDER BY id"
                    )
                ).fetchall()
            )
            assert Decimal(str(filas[1])) == Decimal("0")
            assert Decimal(str(filas[2])) == Decimal("0")

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.downgrade()

            cols_down = {
                c["name"] for c in inspect(conn).get_columns("ajustes_saldo")
            }
            assert "absorbido" not in cols_down
    finally:
        engine.dispose()
