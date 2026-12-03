"""Pruebas de metas respaldadas por cuentas y doble conteo (Partes S y C — V2c)."""
from __future__ import annotations

from dataclasses import fields
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
import sqlite3
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.database import Base
from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    PropositoApartado,
    TipoCuenta,
)
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.movimiento_meta import MovimientoMeta, TipoMovimientoMeta
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.transaccion import Transaccion
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.schemas.meta import MetaCreate
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.services import meta_service, metas_cuentas_service, permitirse_service
from app.services.perfil_financiero_service import _recolectar_bancas
from app.utils.fecha import TZ_ARGENTINA
from tests.reloj import fijar_hoy

HOY_TEST = date(2026, 11, 20)
CREACION_BASE = datetime.combine(HOY_TEST, time(12, 0), tzinfo=TZ_ARGENTINA)


@pytest.fixture(autouse=True)
def _entorno_aislado(monkeypatch):
    """Compatibilidad SQLite JSONB/UUID, fecha fija y guarda contra red/dólar."""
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
    fijar_hoy(monkeypatch, HOY_TEST)

    def _prohibido_dolar(*_args, **_kwargs):
        raise AssertionError("No debía consultarse la cotización del dólar.")

    monkeypatch.setattr(
        meta_service, "_obtener_cotizacion_referencia_meta", _prohibido_dolar
    )

    yield

    if not had_sqlite:
        specs = getattr(
            getattr(JSONB, "_compiler_dispatcher", None), "specs", None
        )
        if isinstance(specs, dict):
            specs.pop("sqlite", None)


@pytest.fixture
def db() -> Session:
    """Sesión SQLite en memoria con el esquema ORM completo."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = session_cls()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _crear_usuario(db: Session, sufijo: str = "1") -> Usuario:
    u = Usuario(
        id=uuid.uuid4(),
        email=f"vc2c_{sufijo}_{uuid.uuid4().hex[:6]}@argentum.com",
        nombre=f"Persona {sufijo}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=CREACION_BASE,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _crear_cuenta(
    db: Session,
    usuario_id: uuid.UUID,
    nombre: str,
    moneda: Moneda,
    saldo: Decimal,
    tipo_cuenta: TipoCuenta = TipoCuenta.DIA_A_DIA,
    proposito_apartado: PropositoApartado | None = None,
    estado: EstadoBilletera = EstadoBilletera.ACTIVA,
    entidad_id: str | None = None,
) -> Billetera:
    es_inv = tipo_cuenta == TipoCuenta.INVERSION
    b = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo,
        saldo_actual=saldo,
        fecha_saldo=date(2026, 11, 1),
        tiene_punto_partida=True,
        es_efectivo=False,
        es_inversion=es_inv,
        tipo_cuenta=tipo_cuenta,
        proposito_apartado=proposito_apartado,
        entidad_id=entidad_id,
        estado=estado,
        fecha_creacion=CREACION_BASE,
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def _crear_meta(
    db: Session,
    usuario_id: uuid.UUID,
    nombre: str,
    objetivo: Decimal,
    moneda: Moneda = Moneda.ARS,
    estado: EstadoMeta = EstadoMeta.ACTIVA,
) -> Meta:
    return meta_service.crear_meta(
        db,
        usuario_id,
        MetaCreate(
            nombre=nombre,
            monto_objetivo=objetivo,
            moneda=moneda,
            estado=estado,
        ),
    )


def _registrar_mov(
    db: Session,
    usuario_id: uuid.UUID,
    meta_id: uuid.UUID,
    billetera_id: uuid.UUID,
    monto: Decimal,
    tipo: TipoMovimientoMeta,
    moneda: Moneda = Moneda.ARS,
    fecha: date = HOY_TEST,
) -> MovimientoMeta:
    return meta_service.registrar_movimiento(
        db,
        usuario_id,
        meta_id,
        MovimientoMetaCreate(
            tipo=tipo,
            monto=monto,
            moneda_movimiento=moneda,
            billetera_id=billetera_id,
            fecha=fecha,
        ),
    )


def _setup_uc1(db: Session, saldo_reserva: Decimal = Decimal("300000")):
    """Arma la persona de UC.1: Galicia 500k, Reserva apartado ahorro y Viaje +300k."""
    u = _crear_usuario(db, "uc1")
    galicia = _crear_cuenta(
        db, u.id, "Galicia", Moneda.ARS, Decimal("500000"), TipoCuenta.DIA_A_DIA
    )
    reserva = _crear_cuenta(
        db,
        u.id,
        "Reserva",
        Moneda.ARS,
        saldo_reserva,
        TipoCuenta.APARTADO,
        PropositoApartado.AHORRO,
    )
    viaje = _crear_meta(db, u.id, "Viaje", Decimal("1000000"), Moneda.ARS)
    _registrar_mov(
        db, u.id, viaje.id, galicia.id, Decimal("300000"), TipoMovimientoMeta.APORTE
    )
    db.refresh(galicia)
    db.refresh(reserva)
    db.refresh(viaje)
    return u, galicia, reserva, viaje


# ==============================================================================
# PARTE S — FUNCIONES PURAS (MC.1 a MC.3)
# ==============================================================================


def test_mc1_aportado_fuera():
    """MC.1: aportado_fuera devuelve max(0, monto_actual - aportes_en_cuentas)."""
    fn = metas_cuentas_service.aportado_fuera
    assert fn(Decimal("300000"), Decimal("0")) == Decimal("300000.00")
    assert fn(Decimal("300000"), Decimal("300000")) == Decimal("0.00")
    assert fn(Decimal("200000"), Decimal("300000")) == Decimal("0.00")
    assert fn(Decimal("300000"), Decimal("100000")) == Decimal("200000.00")


def test_mc2_avance_puro():
    """MC.2: avance puro sin cuentas, misma moneda, distinta moneda y saldos negativos."""
    fn = metas_cuentas_service.avance
    assert fn(
        Decimal("123456.78"), Decimal("0"), [], Moneda.ARS, None
    ) == Decimal("123456.78")
    assert fn(
        Decimal("300000"), Decimal("300000"), [], Moneda.ARS, None
    ) == Decimal("0.00")
    assert fn(
        Decimal("300000"),
        Decimal("300000"),
        [(Decimal("350000"), Moneda.ARS)],
        Moneda.ARS,
        None,
    ) == Decimal("350000.00")
    assert (
        fn(
            Decimal("0"),
            Decimal("0"),
            [(Decimal("100"), Moneda.USD)],
            Moneda.ARS,
            None,
        )
        is None
    )
    assert fn(
        Decimal("0"),
        Decimal("0"),
        [(Decimal("100"), Moneda.USD)],
        Moneda.ARS,
        Decimal("1200"),
    ) == Decimal("120000.00")
    assert fn(
        Decimal("30"),
        Decimal("0"),
        [(Decimal("120000"), Moneda.ARS), (Decimal("50"), Moneda.USD)],
        Moneda.USD,
        Decimal("1200"),
    ) == Decimal("180.00")
    assert fn(
        Decimal("0"),
        Decimal("0"),
        [(Decimal("100000"), Moneda.ARS)],
        Moneda.USD,
        Decimal("1300"),
    ) == Decimal("76.92")
    assert fn(
        Decimal("0"),
        Decimal("0"),
        [(Decimal("-5000"), Moneda.ARS), (Decimal("10000"), Moneda.ARS)],
        Moneda.ARS,
        None,
    ) == Decimal("10000.00")


def test_mc3_estado_por_avance():
    """MC.3: reglas de estado por avance respetando PAUSADA."""
    fn = metas_cuentas_service.estado_por_avance
    assert fn(EstadoMeta.PAUSADA, Decimal("600"), Decimal("500")) == EstadoMeta.PAUSADA
    assert fn(EstadoMeta.ACTIVA, Decimal("500"), Decimal("500")) == EstadoMeta.COMPLETADA
    assert fn(
        EstadoMeta.COMPLETADA, Decimal("499.99"), Decimal("500")
    ) == EstadoMeta.ACTIVA
    assert fn(EstadoMeta.ACTIVA, Decimal("499.99"), Decimal("500")) == EstadoMeta.ACTIVA


# ==============================================================================
# PARTE S — SERVICIO CON BASE (UC.1 a UC.9)
# ==============================================================================


def test_uc1_unir_con_plata_ya_en_cuenta_true(db: Session):
    """UC.1: unir cuenta con aportes viejos y plata_ya_en_cuenta=True acomoda sin mover saldos."""
    u, galicia, reserva, viaje = _setup_uc1(db)
    assert galicia.saldo_actual == Decimal("200000.00")
    assert viaje.monto_actual == Decimal("300000.00")

    cant_tx_antes = db.execute(select(func.count(Transaccion.id))).scalar_one()
    cant_mov_antes = db.execute(select(func.count(MovimientoMeta.id))).scalar_one()

    assert metas_cuentas_service.pregunta_aportes_viejos(db, viaje) is True

    with pytest.raises(HTTPException) as exc:
        metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, None)
    assert exc.value.status_code == 400
    assert (
        exc.value.detail
        == "Falta saber si lo que ya aportaste está en esa cuenta."
    )
    assert db.execute(select(func.count(MetaCuenta.id))).scalar_one() == 0

    vinculo = metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, True)
    assert vinculo.meta_id == viaje.id
    assert vinculo.billetera_id == reserva.id

    db.refresh(galicia)
    db.refresh(reserva)
    db.refresh(viaje)
    assert viaje.aportes_en_cuentas == Decimal("300000.00")
    assert metas_cuentas_service.avance_meta(db, viaje) == Decimal("300000.00")
    assert metas_cuentas_service.pregunta_aportes_viejos(db, viaje) is False
    assert viaje.estado == EstadoMeta.ACTIVA
    assert galicia.saldo_actual == Decimal("200000.00")
    assert reserva.saldo_actual == Decimal("300000.00")
    assert db.execute(select(func.count(Transaccion.id))).scalar_one() == cant_tx_antes
    assert (
        db.execute(select(func.count(MovimientoMeta.id))).scalar_one()
        == cant_mov_antes
    )


def test_uc2_unir_con_plata_ya_en_cuenta_false(db: Session):
    """UC.2: unir con plata_ya_en_cuenta=False deja aportes_en_cuentas en 0 y suma ambos."""
    u, _, reserva, viaje = _setup_uc1(db)
    metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, False)
    db.refresh(viaje)
    assert viaje.aportes_en_cuentas == Decimal("0.00")
    assert metas_cuentas_service.avance_meta(db, viaje) == Decimal("600000.00")


def test_uc3_acomodo_con_minimo_nunca_baja_avance(db: Session):
    """UC.3: acomodo usa min(aportado_fuera, saldo) para que el avance nunca baje."""
    u1, _, res_chica, viaje1 = _setup_uc1(db, saldo_reserva=Decimal("100000"))
    metas_cuentas_service.unir_cuenta(db, u1.id, viaje1.id, res_chica.id, True)
    db.refresh(viaje1)
    assert viaje1.aportes_en_cuentas == Decimal("100000.00")
    assert metas_cuentas_service.avance_meta(db, viaje1) == Decimal("300000.00")

    u2, _, res_grande, viaje2 = _setup_uc1(db, saldo_reserva=Decimal("350000"))
    metas_cuentas_service.unir_cuenta(db, u2.id, viaje2.id, res_grande.id, True)
    db.refresh(viaje2)
    assert viaje2.aportes_en_cuentas == Decimal("300000.00")
    assert metas_cuentas_service.avance_meta(db, viaje2) == Decimal("350000.00")


def test_uc4_validaciones_unir_cuenta(db: Session):
    """UC.4: validaciones y mensajes exactos al unir cuentas; inversión sí se une."""
    u = _crear_usuario(db, "uc4")
    otro = _crear_usuario(db, "uc4_otro")
    viaje = _crear_meta(db, u.id, "Viaje", Decimal("1000000"), Moneda.ARS)
    auto = _crear_meta(db, u.id, "Auto", Decimal("5000000"), Moneda.ARS)

    dia_a_dia = _crear_cuenta(
        db, u.id, "Galicia", Moneda.ARS, Decimal("100000"), TipoCuenta.DIA_A_DIA
    )
    ap_gastos = _crear_cuenta(
        db,
        u.id,
        "Servicios",
        Moneda.ARS,
        Decimal("50000"),
        TipoCuenta.APARTADO,
        PropositoApartado.GASTOS_MES,
    )
    ap_arch = _crear_cuenta(
        db,
        u.id,
        "Vieja",
        Moneda.ARS,
        Decimal("50000"),
        TipoCuenta.APARTADO,
        PropositoApartado.AHORRO,
        estado=EstadoBilletera.ARCHIVADA,
    )
    cta_otro = _crear_cuenta(
        db,
        otro.id,
        "Ajena",
        Moneda.ARS,
        Decimal("50000"),
        TipoCuenta.APARTADO,
        PropositoApartado.AHORRO,
    )
    reserva = _crear_cuenta(
        db,
        u.id,
        "Reserva",
        Moneda.ARS,
        Decimal("100000"),
        TipoCuenta.APARTADO,
        PropositoApartado.AHORRO,
    )
    inv_ars = _crear_cuenta(
        db, u.id, "Balanz", Moneda.ARS, Decimal("200000"), TipoCuenta.INVERSION
    )

    casos_invalidos = [
        (
            dia_a_dia.id,
            400,
            "Solo se puede unir un apartado para ahorrar o una cuenta de inversión.",
        ),
        (
            ap_gastos.id,
            400,
            "Solo se puede unir un apartado para ahorrar o una cuenta de inversión.",
        ),
        (ap_arch.id, 400, "Esa cuenta está archivada."),
        (cta_otro.id, 404, "No se encontró esa cuenta."),
        (uuid.uuid4(), 404, "No se encontró esa cuenta."),
    ]
    for bid, status_esp, msg_esp in casos_invalidos:
        with pytest.raises(HTTPException) as exc:
            metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, bid, False)
        assert exc.value.status_code == status_esp
        assert exc.value.detail == msg_esp
        assert db.execute(select(func.count(MetaCuenta.id))).scalar_one() == 0

    # Unir Reserva a Viaje y luego intentar unirla otra vez a Viaje
    metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, False)
    with pytest.raises(HTTPException) as exc:
        metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, False)
    assert exc.value.status_code == 400
    assert exc.value.detail == "Esa cuenta ya está unida a esta meta."
    assert db.execute(select(func.count(MetaCuenta.id))).scalar_one() == 1

    # Separar, unir Reserva a "Auto" e intentar unirla a "Viaje"
    metas_cuentas_service.separar_cuenta(db, u.id, viaje.id, reserva.id)
    metas_cuentas_service.unir_cuenta(db, u.id, auto.id, reserva.id, False)
    with pytest.raises(HTTPException) as exc:
        metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, False)
    assert exc.value.status_code == 400
    assert exc.value.detail == "Esa cuenta ya es de la meta Auto."
    assert db.execute(select(func.count(MetaCuenta.id))).scalar_one() == 1

    # Una cuenta de inversión ARS sí se une
    v_inv = metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, inv_ars.id, False)
    assert v_inv.billetera_id == inv_ars.id


def test_uc5_otra_moneda_y_cotizacion(db: Session, monkeypatch):
    """UC.5: meta USD con cuenta de inversión ARS, cotización explícita, None y monkeypatch."""
    u = _crear_usuario(db, "uc5")
    dolares = _crear_meta(db, u.id, "Dólares", Decimal("1000"), Moneda.USD)
    inv_ars = _crear_cuenta(
        db, u.id, "Inversión ARS", Moneda.ARS, Decimal("120000"), TipoCuenta.INVERSION
    )

    metas_cuentas_service.unir_cuenta(
        db, u.id, dolares.id, inv_ars.id, False, cotizacion=Decimal("1200")
    )
    assert metas_cuentas_service.avance_meta(
        db, dolares, cotizacion=Decimal("1200")
    ) == Decimal("100.00")

    metas_cuentas_service.separar_cuenta(
        db, u.id, dolares.id, inv_ars.id, cotizacion=Decimal("1200")
    )

    llamadas_none = {"n": 0}

    def _cot_none(db_arg, tipo="blue"):
        llamadas_none["n"] += 1
        return None

    monkeypatch.setattr(
        meta_service, "_obtener_cotizacion_referencia_meta", _cot_none
    )
    with pytest.raises(HTTPException) as exc:
        metas_cuentas_service.unir_cuenta(db, u.id, dolares.id, inv_ars.id, False)
    assert exc.value.status_code == 400
    assert (
        exc.value.detail
        == "No pude conseguir el dólar de hoy. Probá de nuevo en un rato."
    )
    assert db.execute(select(func.count(MetaCuenta.id))).scalar_one() == 0

    llamadas_1500 = {"n": 0}

    def _cot_1500(db_arg, tipo="blue"):
        llamadas_1500["n"] += 1
        return Decimal("1500")

    monkeypatch.setattr(
        meta_service, "_obtener_cotizacion_referencia_meta", _cot_1500
    )
    metas_cuentas_service.unir_cuenta(db, u.id, dolares.id, inv_ars.id, False)
    assert metas_cuentas_service.avance_meta(
        db, dolares, cotizacion=Decimal("1500")
    ) == Decimal("80.00")

    # avance_meta sin cotización -> None y 0 llamadas a _obtener_cotizacion_referencia_meta
    llamadas_avance = {"n": 0}

    def _contar_llamadas(db_arg, tipo="blue"):
        llamadas_avance["n"] += 1
        return Decimal("1500")

    monkeypatch.setattr(
        meta_service, "_obtener_cotizacion_referencia_meta", _contar_llamadas
    )
    assert metas_cuentas_service.avance_meta(db, dolares) is None
    assert llamadas_avance["n"] == 0


def test_uc6_cambio_de_estado_y_pausada(db: Session):
    """UC.6: unir completa si llega al objetivo y separar vuelve a activa; pausada no cambia."""
    u = _crear_usuario(db, "uc6")
    meta_act = _crear_meta(db, u.id, "Meta Activa", Decimal("250000"), Moneda.ARS)
    ap1 = _crear_cuenta(
        db,
        u.id,
        "Apartado 1",
        Moneda.ARS,
        Decimal("300000"),
        TipoCuenta.APARTADO,
        PropositoApartado.AHORRO,
    )

    metas_cuentas_service.unir_cuenta(db, u.id, meta_act.id, ap1.id, False)
    db.refresh(meta_act)
    assert meta_act.estado == EstadoMeta.COMPLETADA

    metas_cuentas_service.separar_cuenta(db, u.id, meta_act.id, ap1.id)
    db.refresh(meta_act)
    assert meta_act.estado == EstadoMeta.ACTIVA

    meta_paus = _crear_meta(
        db,
        u.id,
        "Meta Pausada",
        Decimal("250000"),
        Moneda.ARS,
        estado=EstadoMeta.PAUSADA,
    )
    metas_cuentas_service.unir_cuenta(db, u.id, meta_paus.id, ap1.id, False)
    db.refresh(meta_paus)
    assert meta_paus.estado == EstadoMeta.PAUSADA

    metas_cuentas_service.separar_cuenta(db, u.id, meta_paus.id, ap1.id)
    db.refresh(meta_paus)
    assert meta_paus.estado == EstadoMeta.PAUSADA


def test_uc7_separar_cuenta_despues_de_uc1(db: Session):
    """UC.7: separar borra vínculo, mantiene aportes_en_cuentas y saldos, y 404 al repetir."""
    u, galicia, reserva, viaje = _setup_uc1(db)
    metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, True)
    metas_cuentas_service.separar_cuenta(db, u.id, viaje.id, reserva.id)

    db.refresh(galicia)
    db.refresh(reserva)
    db.refresh(viaje)
    assert db.execute(select(func.count(MetaCuenta.id))).scalar_one() == 0
    assert viaje.aportes_en_cuentas == Decimal("300000.00")
    assert metas_cuentas_service.avance_meta(db, viaje) == Decimal("0.00")
    assert metas_cuentas_service.pregunta_aportes_viejos(db, viaje) is False
    assert galicia.saldo_actual == Decimal("200000.00")
    assert reserva.saldo_actual == Decimal("300000.00")

    with pytest.raises(HTTPException) as exc:
        metas_cuentas_service.separar_cuenta(db, u.id, viaje.id, reserva.id)
    assert exc.value.status_code == 404
    assert exc.value.detail == "Esa cuenta no está unida a esta meta."


def test_uc8_recalcular_acumulado_con_cuentas(db: Session):
    """UC.8: retiro recorta aportes_en_cuentas; aporte suma al avance y completa con aviso."""
    u, galicia, reserva, viaje = _setup_uc1(db)
    metas_cuentas_service.unir_cuenta(db, u.id, viaje.id, reserva.id, True)

    _registrar_mov(
        db, u.id, viaje.id, galicia.id, Decimal("100000"), TipoMovimientoMeta.RETIRO
    )
    db.refresh(viaje)
    assert viaje.monto_actual == Decimal("200000.00")
    assert viaje.aportes_en_cuentas == Decimal("200000.00")
    assert metas_cuentas_service.avance_meta(db, viaje) == Decimal("300000.00")

    _registrar_mov(
        db, u.id, viaje.id, galicia.id, Decimal("50000"), TipoMovimientoMeta.APORTE
    )
    db.refresh(viaje)
    assert viaje.monto_actual == Decimal("250000.00")
    assert viaje.aportes_en_cuentas == Decimal("200000.00")
    assert metas_cuentas_service.avance_meta(db, viaje) == Decimal("350000.00")

    # Segunda persona: Moto objetivo 400k, aporte viejo 300k, unida con True a apartado 300k
    u2 = _crear_usuario(db, "uc8_moto")
    gal2 = _crear_cuenta(
        db, u2.id, "Galicia", Moneda.ARS, Decimal("1000000"), TipoCuenta.DIA_A_DIA
    )
    ap2 = _crear_cuenta(
        db,
        u2.id,
        "Apartado Moto",
        Moneda.ARS,
        Decimal("300000"),
        TipoCuenta.APARTADO,
        PropositoApartado.AHORRO,
    )
    moto = _crear_meta(db, u2.id, "Moto", Decimal("400000"), Moneda.ARS)
    _registrar_mov(
        db, u2.id, moto.id, gal2.id, Decimal("300000"), TipoMovimientoMeta.APORTE
    )
    metas_cuentas_service.unir_cuenta(db, u2.id, moto.id, ap2.id, True)

    _registrar_mov(
        db, u2.id, moto.id, gal2.id, Decimal("100000"), TipoMovimientoMeta.APORTE
    )
    db.refresh(moto)
    assert metas_cuentas_service.avance_meta(db, moto) == Decimal("400000.00")
    assert moto.estado == EstadoMeta.COMPLETADA

    notif = db.execute(
        select(Notificacion).where(
            Notificacion.usuario_id == u2.id,
            Notificacion.tipo == TipoNotificacion.META_ALCANZADA,
            Notificacion.entidad_id == moto.id,
        )
    ).scalar_one_or_none()
    assert notif is not None


def test_uc9_metas_sin_cuentas_igual_que_antes(db: Session):
    """UC.9: meta sin cuentas da idéntico monto_actual y estado que el cálculo viejo."""

    def _calculo_viejo(movs: list[MovimientoMeta], objetivo: Decimal, estado: EstadoMeta):
        acum = Decimal("0.00")
        for mov in sorted(movs, key=lambda m: (m.fecha, str(m.id))):
            imp = Decimal(str(mov.monto)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if mov.tipo == TipoMovimientoMeta.APORTE:
                acum += imp
            else:
                acum -= imp
        acum = acum.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        est = estado
        if est != EstadoMeta.PAUSADA:
            if acum >= objetivo:
                est = EstadoMeta.COMPLETADA
            elif est == EstadoMeta.COMPLETADA and acum < objetivo:
                est = EstadoMeta.ACTIVA
        return acum, est

    u = _crear_usuario(db, "uc9")
    gal = _crear_cuenta(
        db, u.id, "Galicia", Moneda.ARS, Decimal("500000"), TipoCuenta.DIA_A_DIA
    )
    meta = _crear_meta(db, u.id, "Notebook", Decimal("250000"), Moneda.ARS)

    secuencia = [
        (Decimal("150000"), TipoMovimientoMeta.APORTE),
        (Decimal("100000"), TipoMovimientoMeta.APORTE),
        (Decimal("40000"), TipoMovimientoMeta.RETIRO),
    ]
    estado_ref = EstadoMeta.ACTIVA
    for monto, tipo in secuencia:
        _registrar_mov(db, u.id, meta.id, gal.id, monto, tipo)
        db.refresh(meta)
        movs = (
            db.execute(
                select(MovimientoMeta).where(MovimientoMeta.meta_id == meta.id)
            )
            .scalars()
            .all()
        )
        acum_esp, estado_ref = _calculo_viejo(movs, meta.monto_objetivo, estado_ref)
        assert meta.monto_actual == acum_esp
        assert meta.estado == estado_ref


# ==============================================================================
# PARTE C — QUE NO SE CUENTE DOS VECES (DC.1 y DC.2)
# ==============================================================================


def test_dc1_permitirse_no_cuenta_dos_veces(db: Session):
    """DC.1: en permitirse, unir con True resta 300k de metas y ahorros_total; False no cambia."""
    u1, _, reserva1, viaje1 = _setup_uc1(db)
    antes_true = permitirse_service.recolectar(db, u1, hoy=HOY_TEST)
    metas_cuentas_service.unir_cuenta(db, u1.id, viaje1.id, reserva1.id, True)
    despues_true = permitirse_service.recolectar(db, u1, hoy=HOY_TEST)

    assert antes_true.metas == Decimal("300000.00")
    assert despues_true.metas == Decimal("0.00")
    assert antes_true.apartados == Decimal("300000.00")
    assert despues_true.apartados == Decimal("300000.00")
    assert antes_true.ahorros_total - despues_true.ahorros_total == Decimal("300000.00")
    for campo in fields(antes_true):
        if campo.name in ("metas", "ahorros_total"):
            continue
        assert getattr(despues_true, campo.name) == getattr(antes_true, campo.name)

    u2, _, reserva2, viaje2 = _setup_uc1(db)
    antes_false = permitirse_service.recolectar(db, u2, hoy=HOY_TEST)
    metas_cuentas_service.unir_cuenta(db, u2.id, viaje2.id, reserva2.id, False)
    despues_false = permitirse_service.recolectar(db, u2, hoy=HOY_TEST)
    assert despues_false == antes_false


def test_dc2_bancas_no_cuenta_dos_veces(db: Session):
    """DC.2: en bancas, unir Fondo (200k) a Imprevistos (200k) con True pasa de 5 a 3 meses."""
    u = _crear_usuario(db, "dc2")
    galicia = _crear_cuenta(
        db, u.id, "Galicia", Moneda.ARS, Decimal("300000"), TipoCuenta.DIA_A_DIA
    )
    imprevistos = _crear_meta(db, u.id, "Imprevistos", Decimal("500000"), Moneda.ARS)
    _registrar_mov(
        db,
        u.id,
        imprevistos.id,
        galicia.id,
        Decimal("200000"),
        TipoMovimientoMeta.APORTE,
    )
    fondo = _crear_cuenta(
        db,
        u.id,
        "Fondo",
        Moneda.ARS,
        Decimal("200000"),
        TipoCuenta.APARTADO,
        PropositoApartado.AHORRO,
    )
    db.refresh(galicia)
    assert galicia.saldo_actual == Decimal("100000.00")

    fila_antes, info_antes = _recolectar_bancas(
        db=db,
        usuario=u,
        hoy_ref=HOY_TEST,
        moneda="ARS",
        compra_hoy=Decimal("1000"),
        venta_hoy=Decimal("1000"),
        gastos_serie=[Decimal("100000")],
        cobertura=None,
        datos_viejos=False,
    )
    assert fila_antes is not None
    assert fila_antes["texto"] == "Te bancás 5 meses."
    assert fila_antes["notas"] == [
        "Contando $200.000 que apartaste para imprevistos."
    ]
    assert info_antes["plata"] == Decimal("300000")

    metas_cuentas_service.unir_cuenta(db, u.id, imprevistos.id, fondo.id, True)

    fila_desp, info_desp = _recolectar_bancas(
        db=db,
        usuario=u,
        hoy_ref=HOY_TEST,
        moneda="ARS",
        compra_hoy=Decimal("1000"),
        venta_hoy=Decimal("1000"),
        gastos_serie=[Decimal("100000")],
        cobertura=None,
        datos_viejos=False,
    )
    assert fila_desp is not None
    assert fila_desp["texto"] == "Te bancás 3 meses."
    assert fila_desp["notas"] == []
    assert fila_desp["accion"] is None
    assert info_desp["plata"] == Decimal("300000")
