# -*- coding: utf-8 -*-
"""Pruebas K5 demo robusta (DR.1 a DR.4): duplicados creados por usuarios."""
from __future__ import annotations

import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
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
from app.models.meta import Meta
from app.models.movimiento_meta import MovimientoMeta
from app.models.presupuesto import (
    EstadoPresupuesto,
    PeriodoPresupuestoTipo,
    Presupuesto,
    RenovacionPresupuesto,
)
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.subcategoria import Subcategoria
from app.models.suscripcion import Suscripcion
from app.models.tarjeta_credito import RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda, Usuario
from app.routers.billeteras import CrearBilleteraRequest, create_billetera
from app.schemas.meta import MetaCreate
from app.schemas.suscripcion import SuscripcionCreate
from app.schemas.tarjeta_credito import TarjetaCreditoCreate
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    conciliacion_service,
    meta_service,
    suscripcion_service,
    tarjeta_service,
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


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _usuario_demo(db: Session) -> Usuario:
    return db.execute(
        select(Usuario).where(Usuario.email == EMAIL_DEMO)
    ).scalar_one()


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
        "mm": db.execute(
            select(func.count(MovimientoMeta.id))
            .join(Meta, MovimientoMeta.meta_id == Meta.id)
            .where(Meta.usuario_id == uid)
        ).scalar_one(),
        "cuotas": db.execute(
            select(func.count(Cuota.id))
            .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .where(GrupoCuotas.usuario_id == uid)
        ).scalar_one(),
        "billeteras": db.execute(
            select(func.count(Billetera.id)).where(Billetera.usuario_id == uid)
        ).scalar_one(),
        "tarjetas": db.execute(
            select(func.count(TarjetaCredito.id)).where(
                TarjetaCredito.usuario_id == uid
            )
        ).scalar_one(),
        "metas": db.execute(
            select(func.count(Meta.id)).where(Meta.usuario_id == uid)
        ).scalar_one(),
        "presupuestos": db.execute(
            select(func.count(Presupuesto.id)).where(
                Presupuesto.usuario_id == uid
            )
        ).scalar_one(),
        "suscripciones": db.execute(
            select(func.count(Suscripcion.id)).where(
                Suscripcion.usuario_id == uid
            )
        ).scalar_one(),
    }


def _preparar_escenario_duplicados(db: Session, monkeypatch) -> dict[str, object]:
    """
    Crea la demo al 02/12/2026 y agrega por los servicios oficiales una copia
    con el mismo nombre de cada entidad buscada por nombre en el generador.
    """
    fijar_hoy(monkeypatch, HOY_BASE)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_BASE)
    u = _usuario_demo(db)

    billes_orig = {
        b.nombre: b
        for b in db.execute(
            select(Billetera).where(Billetera.usuario_id == u.id)
        ).scalars().all()
    }
    b_galicia_orig = billes_orig["Galicia"]
    b_orig_ids = {b.nombre: b.id for b in billes_orig.values()}

    t_visa_orig = db.execute(
        select(TarjetaCredito).where(TarjetaCredito.usuario_id == u.id)
    ).scalar_one()
    meta_brasil_orig = db.execute(
        select(Meta).where(
            Meta.usuario_id == u.id,
            Meta.nombre == "Viaje a Brasil",
        )
    ).scalar_one()
    pres_super_orig = db.execute(
        select(Presupuesto).where(
            Presupuesto.usuario_id == u.id,
            Presupuesto.nombre == "Supermercado",
        )
    ).scalar_one()
    sub_spotify_orig = db.execute(
        select(Suscripcion).where(
            Suscripcion.usuario_id == u.id,
            Suscripcion.nombre == "Spotify",
        )
    ).scalar_one()

    cat_ocio = db.execute(
        select(Categoria).where(Categoria.nombre == "Ocio")
    ).scalar_one()
    sub_streaming = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == cat_ocio.id,
            Subcategoria.nombre == "Streaming",
        )
    ).scalar_one()

    # Crear entidades duplicadas mediante los servicios oficiales de la app
    with _fijar_hoy(HOY_BASE):
        b_galicia_dup = create_billetera(
            CrearBilleteraRequest(
                nombre="Galicia",
                moneda=Moneda.ARS,
                saldo_inicial=Decimal("12345.00"),
                fecha_saldo=HOY_BASE,
                es_principal=False,
            ),
            db=db,
            current_user=u,
        )
        t_visa_dup = tarjeta_service.crear_tarjeta(
            db,
            u.id,
            TarjetaCreditoCreate(
                nombre="•••• 4521",
                apodo="Visa Galicia",
                red=RedTarjeta.VISA,
                billetera_id=b_galicia_dup.id,
                proximo_cierre=date(2026, 12, 18),
                proximo_vencimiento=date(2027, 1, 5),
                limite_credito=Decimal("900000.00"),
                moneda=Moneda.ARS,
            ),
        )
        meta_brasil_dup = meta_service.crear_meta(
            db,
            u.id,
            MetaCreate(
                nombre="Viaje a Brasil",
                monto_objetivo=Decimal("500000.00"),
                moneda=Moneda.ARS,
            ),
        )
        # El servicio impide dos presupuestos activos con igual nombre, pero
        # puede coexistir uno finalizado (o de historial) con el mismo nombre.
        pres_super_dup = Presupuesto(
            usuario_id=u.id,
            nombre="Supermercado",
            monto=Decimal("200000.00"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.MANUAL,
            estado=EstadoPresupuesto.FINALIZADO,
        )
        db.add(pres_super_dup)
        db.commit()
        db.refresh(pres_super_dup)
        sub_spotify_dup = suscripcion_service.crear_suscripcion(
            db,
            u.id,
            SuscripcionCreate(
                nombre="Spotify",
                monto=Decimal("1500.00"),
                moneda="ARS",
                frecuencia="mensual",
                proximo_cobro=date(2026, 12, 4),
                vigente_desde=HOY_BASE,
                billetera_id=b_galicia_dup.id,
                categoria_id=cat_ocio.id,
                subcategoria_id=sub_streaming.id,
            ),
        )

    # Asegurar que las filas agregadas tengan fecha_creacion posterior a la original
    for orig, dup in (
        (b_galicia_orig, b_galicia_dup),
        (t_visa_orig, t_visa_dup),
        (meta_brasil_orig, meta_brasil_dup),
        (pres_super_orig, pres_super_dup),
        (sub_spotify_orig, sub_spotify_dup),
    ):
        fc_orig = _utc(orig.fecha_creacion)
        fc_dup = _utc(dup.fecha_creacion)
        if fc_dup <= fc_orig:
            dup.fecha_creacion = fc_orig + timedelta(minutes=5)
    db.commit()

    return {
        "usuario_id": u.id,
        "b_orig_ids": b_orig_ids,
        "b_galicia_orig_id": b_galicia_orig.id,
        "b_galicia_dup_id": b_galicia_dup.id,
        "t_visa_orig_id": t_visa_orig.id,
        "t_visa_dup_id": t_visa_dup.id,
        "meta_brasil_orig_id": meta_brasil_orig.id,
        "meta_brasil_dup_id": meta_brasil_dup.id,
        "pres_super_orig_id": pres_super_orig.id,
        "pres_super_dup_id": pres_super_dup.id,
        "sub_spotify_orig_id": sub_spotify_orig.id,
        "sub_spotify_dup_id": sub_spotify_dup.id,
    }


def _snapshot_entidades_agregadas(
    db: Session,
    ids: dict[str, object],
) -> dict[str, tuple]:
    """Toma foto de los campos de las entidades agregadas para verificar inmutabilidad."""
    b = db.get(Billetera, ids["b_galicia_dup_id"])
    t = db.get(TarjetaCredito, ids["t_visa_dup_id"])
    m = db.get(Meta, ids["meta_brasil_dup_id"])
    p = db.get(Presupuesto, ids["pres_super_dup_id"])
    s = db.get(Suscripcion, ids["sub_spotify_dup_id"])
    assert b and t and m and p and s
    precio = suscripcion_service.obtener_precio_vigente(db, s.id, HOY_ENERO)
    assert precio is not None
    return {
        "billetera": (
            b.nombre,
            b.moneda,
            Decimal(str(b.saldo_inicial)).quantize(CENTAVO),
            Decimal(str(b.saldo_actual)).quantize(CENTAVO),
            b.es_principal,
            b.es_efectivo,
            b.es_inversion,
            b.estado,
            b.fecha_saldo,
        ),
        "tarjeta": (
            t.nombre,
            t.apodo,
            t.red,
            t.billetera_id,
            t.dia_cierre,
            t.dia_vencimiento,
            Decimal(str(t.limite_credito)).quantize(CENTAVO),
            t.moneda,
            t.estado,
        ),
        "meta": (
            m.nombre,
            Decimal(str(m.monto_objetivo)).quantize(CENTAVO),
            Decimal(str(m.monto_actual)).quantize(CENTAVO),
            m.moneda,
            m.estado,
        ),
        "presupuesto": (
            p.nombre,
            Decimal(str(p.monto)).quantize(CENTAVO),
            p.moneda,
            p.periodo,
            p.renovacion,
            p.estado,
            p.eliminado_en,
        ),
        "suscripcion": (
            s.nombre,
            s.estado,
            s.frecuencia,
            s.proximo_cobro,
            s.billetera_id,
            s.tarjeta_id,
            s.categoria_id,
            s.subcategoria_id,
            Decimal(str(precio.monto)).quantize(CENTAVO),
            precio.moneda,
        ),
    }


def test_dr1_ponerse_al_dia_con_entidades_duplicadas(db: Session, monkeypatch):
    """
    DR.1: con entidades duplicadas por nombre, ejecutar_ponerse_al_dia al 10/01/2027
    no falla, usa siempre las entidades originales del generador y deja intactas
    las agregadas por terceros.
    """
    ids = _preparar_escenario_duplicados(db, monkeypatch)
    uid = ids["usuario_id"]

    tx_ids_antes = set(
        db.execute(
            select(Transaccion.id).where(Transaccion.usuario_id == uid)
        ).scalars().all()
    )
    tr_ids_antes = set(
        db.execute(
            select(TransferenciaInterna.id).where(
                TransferenciaInterna.usuario_id == uid
            )
        ).scalars().all()
    )
    mm_ids_antes = set(
        db.execute(
            select(MovimientoMeta.id)
            .join(Meta, MovimientoMeta.meta_id == Meta.id)
            .where(Meta.usuario_id == uid)
        ).scalars().all()
    )
    snap_antes = _snapshot_entidades_agregadas(db, ids)

    fijar_hoy(monkeypatch, HOY_ENERO)
    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)

    # 1. Cobro nuevo de Spotify (25/12/2026) va a la suscripción y tarjeta originales
    cobros_spotify_nuevos = [
        tx
        for tx in db.execute(
            select(Transaccion).where(
                Transaccion.usuario_id == uid,
                Transaccion.suscripcion_id.in_(
                    [ids["sub_spotify_orig_id"], ids["sub_spotify_dup_id"]]
                ),
            )
        ).scalars().all()
        if tx.id not in tx_ids_antes
    ]
    assert len(cobros_spotify_nuevos) >= 1
    for tx in cobros_spotify_nuevos:
        assert tx.suscripcion_id == ids["sub_spotify_orig_id"]
        assert tx.tarjeta_id == ids["t_visa_orig_id"]
        assert tx.billetera_id == ids["b_galicia_orig_id"]
        assert Decimal(str(tx.monto)).quantize(CENTAVO) == Decimal("4299.00")

    # 2. Gastos y movimientos nuevos en Galicia y tarjeta van a las originales
    tx_nuevas = [
        tx
        for tx in db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid)
        ).scalars().all()
        if tx.id not in tx_ids_antes
    ]
    assert len(tx_nuevas) > 0
    assert any(tx.billetera_id == ids["b_galicia_orig_id"] for tx in tx_nuevas)
    assert any(tx.tarjeta_id == ids["t_visa_orig_id"] for tx in tx_nuevas)
    assert all(tx.billetera_id != ids["b_galicia_dup_id"] for tx in tx_nuevas)
    assert all(tx.tarjeta_id != ids["t_visa_dup_id"] for tx in tx_nuevas)

    # 3. Transferencias nuevas desde Galicia salen de la Galicia original
    tr_nuevas = [
        tr
        for tr in db.execute(
            select(TransferenciaInterna).where(
                TransferenciaInterna.usuario_id == uid
            )
        ).scalars().all()
        if tr.id not in tr_ids_antes
    ]
    assert len(tr_nuevas) > 0
    assert all(
        tr.billetera_origen_id == ids["b_galicia_orig_id"] for tr in tr_nuevas
    )
    assert all(
        tr.billetera_origen_id != ids["b_galicia_dup_id"]
        and tr.billetera_destino_id != ids["b_galicia_dup_id"]
        for tr in tr_nuevas
    )

    # 4. Movimientos nuevos de meta Viaje a Brasil van a la meta original
    mm_nuevos = [
        mm
        for mm in db.execute(
            select(MovimientoMeta)
            .join(Meta, MovimientoMeta.meta_id == Meta.id)
            .where(Meta.usuario_id == uid)
        ).scalars().all()
        if mm.id not in mm_ids_antes
    ]
    mm_brasil_nuevos = [
        mm
        for mm in mm_nuevos
        if mm.meta_id in (ids["meta_brasil_orig_id"], ids["meta_brasil_dup_id"])
    ]
    assert len(mm_brasil_nuevos) >= 2
    assert all(
        mm.meta_id == ids["meta_brasil_orig_id"] for mm in mm_brasil_nuevos
    )
    assert all(
        mm.billetera_id != ids["b_galicia_dup_id"] for mm in mm_nuevos
    )

    # 5. Las entidades agregadas siguen existiendo con exactamente los mismos campos
    db.expire_all()
    snap_despues = _snapshot_entidades_agregadas(db, ids)
    assert snap_despues == snap_antes


def test_dr2_saldos_cuadrados_en_billeteras_del_generador(
    db: Session, monkeypatch
):
    """
    DR.2: tras DR.1, cada billetera del generador cumple
    calcular_saldo_teorico(hoy) == saldo_actual.
    """
    ids = _preparar_escenario_duplicados(db, monkeypatch)
    fijar_hoy(monkeypatch, HOY_ENERO)
    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)

    for nombre, bid in ids["b_orig_ids"].items():
        b = db.get(Billetera, bid)
        assert b is not None
        db.refresh(b)
        guardado = Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        teorico = conciliacion_service.calcular_saldo_teorico(
            db, b.id, hasta=HOY_ENERO
        ).quantize(CENTAVO)
        assert guardado == teorico, (
            f"Descuadre en {nombre}: guardado={guardado} != teorico={teorico}"
        )


def test_dr3_segunda_corrida_ponerse_al_dia_no_crea_nada(
    db: Session, monkeypatch
):
    """
    DR.3: una segunda corrida de ejecutar_ponerse_al_dia con el mismo hoy
    no crea ninguna fila nueva.
    """
    ids = _preparar_escenario_duplicados(db, monkeypatch)
    uid = ids["usuario_id"]

    fijar_hoy(monkeypatch, HOY_ENERO)
    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)
    conteos_antes = _conteos_tablas(db, uid)

    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)
    conteos_despues = _conteos_tablas(db, uid)
    assert conteos_despues == conteos_antes


def test_dr4_transaccion_duplicada_por_descripcion_no_falla(
    db: Session, monkeypatch
):
    """
    DR.4: una segunda transacción con la misma fecha y descripción que una
    búsqueda del generador no rompe ejecutar_ponerse_al_dia ni su idempotencia.
    """
    ids = _preparar_escenario_duplicados(db, monkeypatch)
    uid = ids["usuario_id"]
    cat_otros = db.execute(
        select(Categoria).where(Categoria.nombre == "Otros")
    ).scalars().first()
    assert cat_otros is not None

    with _fijar_hoy(HOY_BASE):
        transaccion_service.crear_transaccion(
            db,
            uid,
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO,
                monto=Decimal("5000.00"),
                moneda=Moneda.ARS,
                fecha=date(2026, 10, 6),
                descripcion="Envío plata hermano",
                categoria_id=cat_otros.id,
                metodo_pago=MetodoPago.TRANSFERENCIA,
                billetera_id=ids["b_galicia_dup_id"],
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            ),
        )

    dups = db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == uid,
            Transaccion.fecha == date(2026, 10, 6),
            or_(Transaccion.descripcion == "Envío plata hermano"),
        )
    ).scalars().all()
    assert len(dups) == 2

    fijar_hoy(monkeypatch, HOY_ENERO)
    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)
    conteos_antes = _conteos_tablas(db, uid)

    ejecutar_ponerse_al_dia(db, hoy=HOY_ENERO)
    conteos_despues = _conteos_tablas(db, uid)
    assert conteos_despues == conteos_antes
