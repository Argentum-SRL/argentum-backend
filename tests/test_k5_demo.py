# -*- coding: utf-8 -*-
"""Pruebas K5 Parte L: la demo de Lucía nunca crea futuros inválidos ni se descuadra."""
from __future__ import annotations

import sqlite3
import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import sqlalchemy.types as types
from sqlalchemy import create_engine, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.services.dias_habiles_service
from app.models.ajuste_saldo import AjusteSaldo
from app.models.billetera import Billetera
from app.models.categoria import Categoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda, Usuario
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import (
    conciliacion_service,
    saldo_programado_service,
    transaccion_service,
)
from scripts.demo.generador import (
    _fijar_hoy,
    ejecutar_crear,
    ejecutar_ponerse_al_dia,
)
from scripts.demo.persona import EMAIL_DEMO
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

HOY_BASE = date(2026, 12, 2)
HOY_ENERO = date(2027, 1, 10)
PW_DEMO = "PruebaLocal1234!"
CENTAVO = Decimal("0.01")


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
    """Adapta SQLite en memoria para las pruebas de la demo."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and hasattr(JSONB._compiler_dispatcher, "specs")
        and "sqlite" in JSONB._compiler_dispatcher.specs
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

    monkeypatch.setattr(
        app.services.dias_habiles_service,
        "_obtener_feriados_db_sync",
        lambda anio: [],
    )
    app.services.dias_habiles_service._feriados_cache.update(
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

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture(name="db")
def db_fixture():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    from app.core.database import Base
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    sesion_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = sesion_cls()
    seed_categorias(session)
    try:
        yield session
    finally:
        session.close()


def _usuario_demo(db: Session) -> Usuario:
    return db.execute(
        select(Usuario).where(Usuario.email == EMAIL_DEMO)
    ).scalar_one()


def _billeteras_demo(db: Session, uid: uuid.UUID) -> list[Billetera]:
    return db.execute(
        select(Billetera)
        .where(Billetera.usuario_id == uid)
        .order_by(Billetera.nombre)
    ).scalars().all()


def _conteos_tablas(db: Session, uid: uuid.UUID) -> dict[str, int]:
    return {
        "tx": db.execute(
            select(func.count(Transaccion.id)).where(
                Transaccion.usuario_id == uid
            )
        ).scalar_one(),
        "tr": db.execute(
            select(func.count(TransferenciaInterna.id)).where(
                TransferenciaInterna.usuario_id == uid
            )
        ).scalar_one(),
        "aj": db.execute(
            select(func.count(AjusteSaldo.id))
            .join(Billetera, AjusteSaldo.billetera_id == Billetera.id)
            .where(Billetera.usuario_id == uid)
        ).scalar_one(),
        "rb": db.execute(
            select(func.count(RendimientoBilletera.id))
            .join(Billetera, RendimientoBilletera.billetera_id == Billetera.id)
            .where(Billetera.usuario_id == uid)
        ).scalar_one(),
        "cuotas": db.execute(
            select(func.count(Cuota.id))
            .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .where(GrupoCuotas.usuario_id == uid)
        ).scalar_one(),
    }


def test_td1_crear_sin_transferencias_ni_compras_tarjeta_futuras(
    db: Session, monkeypatch
):
    """TD.1: ejecutar_crear al 02/12/2026 no deja transferencias ni compras tarjeta futuras."""
    fijar_hoy(monkeypatch, HOY_BASE)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_BASE)
    u = _usuario_demo(db)

    transf_fut = db.execute(
        select(TransferenciaInterna).where(
            TransferenciaInterna.usuario_id == u.id,
            TransferenciaInterna.fecha > HOY_BASE,
        )
    ).scalars().all()
    assert len(transf_fut) == 0

    compras_tarj_fut = db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == u.id,
            Transaccion.fecha > HOY_BASE,
            Transaccion.es_cuota_hija.is_(False),
            or_(
                Transaccion.metodo_pago == MetodoPago.CREDITO,
                Transaccion.tarjeta_id.is_not(None),
            ),
        )
    ).scalars().all()
    assert len(compras_tarj_fut) == 0

    # Las cuotas siguientes de compras ya hechas sí pueden vencer después de hoy
    cuotas_fut = db.execute(
        select(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .where(
            GrupoCuotas.usuario_id == u.id,
            Cuota.fecha_vencimiento > HOY_BASE,
        )
    ).scalars().all()
    assert len(cuotas_fut) > 0


def test_td2_saldos_cuadrados_dia_a_dia_y_ponerse_al_dia_idempotente(
    db: Session, monkeypatch
):
    """
    TD.2: día a día del 03/12/2026 al 10/01/2027 cada billetera mantiene
    calcular_saldo_teorico(hoy) == saldo_actual tras aplicar_movimientos_con_fecha_llegada.
    Con el código viejo esto fallaba el 26/12, el 28/12 y el 02/01 por transferencias futuras.
    """
    fijar_hoy(monkeypatch, HOY_BASE)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_BASE)
    u = _usuario_demo(db)

    dia = date(2026, 12, 3)
    while dia <= HOY_ENERO:
        fijar_hoy(monkeypatch, dia)
        with _fijar_hoy(dia):
            saldo_programado_service.aplicar_movimientos_con_fecha_llegada(db)
        for b in _billeteras_demo(db, u.id):
            db.refresh(b)
            guardado = Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
            teorico = conciliacion_service.calcular_saldo_teorico(
                db, b.id, hasta=dia
            ).quantize(CENTAVO)
            assert guardado == teorico, (
                f"Descuadre el {dia} en {b.nombre}: "
                f"guardado={guardado} != teorico={teorico}"
            )
        dia += timedelta(days=1)

    fijar_hoy(monkeypatch, HOY_ENERO)
    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)

    for b in _billeteras_demo(db, u.id):
        db.refresh(b)
        guardado = Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        teorico = conciliacion_service.calcular_saldo_teorico(
            db, b.id, hasta=HOY_ENERO
        ).quantize(CENTAVO)
        assert guardado == teorico

    # Transferencias del 26/12/2026 (MP y USD) y del 02/01/2027 (Efectivo) existen una vez c/u
    billes = {b.nombre: b for b in _billeteras_demo(db, u.id)}
    tr_26_mp = db.execute(
        select(TransferenciaInterna).where(
            TransferenciaInterna.usuario_id == u.id,
            TransferenciaInterna.billetera_destino_id == billes["Mercado Pago"].id,
            TransferenciaInterna.fecha == date(2026, 12, 26),
        )
    ).scalars().all()
    tr_26_usd = db.execute(
        select(TransferenciaInterna).where(
            TransferenciaInterna.usuario_id == u.id,
            TransferenciaInterna.billetera_destino_id == billes["Dólares"].id,
            TransferenciaInterna.fecha == date(2026, 12, 26),
        )
    ).scalars().all()
    tr_02_ef = db.execute(
        select(TransferenciaInterna).where(
            TransferenciaInterna.usuario_id == u.id,
            TransferenciaInterna.billetera_destino_id == billes["Efectivo"].id,
            TransferenciaInterna.fecha == date(2027, 1, 2),
        )
    ).scalars().all()
    assert len(tr_26_mp) == 1
    assert len(tr_26_usd) == 1
    assert len(tr_02_ef) == 1

    # Segunda corrida con el mismo hoy no crea nada
    antes = _conteos_tablas(db, u.id)
    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)
    despues = _conteos_tablas(db, u.id)
    assert despues == antes


def test_td3_ponerse_al_dia_limpia_sobrantes_del_generador_viejo(
    db: Session, monkeypatch
):
    """TD.3: --ponerse-al-dia borra transferencias y compras tarjeta futuras sin mover saldos."""
    fijar_hoy(monkeypatch, HOY_BASE)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_BASE)
    u = _usuario_demo(db)

    billes = {b.nombre: b for b in _billeteras_demo(db, u.id)}
    visa = db.execute(
        select(TarjetaCredito).where(TarjetaCredito.usuario_id == u.id)
    ).scalar_one()
    cat_tecno = db.execute(
        select(Categoria).where(Categoria.nombre == "Tecnología")
    ).scalar_one()

    # Insertar a mano una TransferenciaInterna futura (como el generador viejo)
    tr_vieja = TransferenciaInterna(
        usuario_id=u.id,
        billetera_origen_id=billes["Galicia"].id,
        billetera_destino_id=billes["Mercado Pago"].id,
        monto=Decimal("350000.00"),
        moneda=Moneda.ARS,
        monto_origen=Decimal("350000.00"),
        monto_destino=Decimal("350000.00"),
        moneda_origen=Moneda.ARS,
        moneda_destino=Moneda.ARS,
        fecha=date(2026, 12, 26),
        notas="Fondeo Mercado Pago",
    )
    db.add(tr_vieja)
    db.flush()
    tr_vieja_id = tr_vieja.id

    # Crear por el servicio una compra con tarjeta en 18 cuotas el 20/01/2027
    f_compra = date(2027, 1, 20)
    fijar_hoy(monkeypatch, f_compra)
    with _fijar_hoy(f_compra):
        tx_futura = transaccion_service.crear_transaccion(
            db,
            u.id,
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO,
                monto=Decimal("2619918.70"),
                moneda=Moneda.ARS,
                fecha=f_compra,
                descripcion="Celular iPhone 14",
                categoria_id=cat_tecno.id,
                metodo_pago=MetodoPago.CREDITO,
                tarjeta_id=visa.id,
                billetera_id=billes["Galicia"].id,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                info_cuotas=InfoCuotas(
                    cantidad_cuotas=18,
                    cuota_inicial=1,
                    tiene_interes=True,
                    tasa_interes=Decimal("45.00"),
                    monto_total=Decimal("2619918.70"),
                    proximo_resumen=False,
                ),
            ),
        )
    tx_futura_id = tx_futura.id
    grupo_futuro_id = tx_futura.grupo_cuotas_id
    assert grupo_futuro_id is not None

    # Volver a 02/12/2026 y anotar saldos de cada billetera
    fijar_hoy(monkeypatch, HOY_BASE)
    saldos_antes = {
        b.id: (
            Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO),
            Decimal(str(b.saldo_inicial or 0)).quantize(CENTAVO),
        )
        for b in _billeteras_demo(db, u.id)
    }

    ejecutar_ponerse_al_dia(db, hoy=HOY_BASE)

    assert db.get(TransferenciaInterna, tr_vieja_id) is None
    assert db.get(Transaccion, tx_futura_id) is None
    assert db.get(GrupoCuotas, grupo_futuro_id) is None
    cuotas_restantes = db.execute(
        select(Cuota).where(Cuota.grupo_id == grupo_futuro_id)
    ).scalars().all()
    assert len(cuotas_restantes) == 0

    for b in _billeteras_demo(db, u.id):
        db.refresh(b)
        actual = Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        inicial = Decimal(str(b.saldo_inicial or 0)).quantize(CENTAVO)
        assert (actual, inicial) == saldos_antes[b.id], (
            f"Saldo alterado en {b.nombre}: {(actual, inicial)} != {saldos_antes[b.id]}"
        )
