"""
Tests de pago adelantado de resumen de tarjeta de crédito.

Verifica que cuando un resumen se paga antes de su fecha de vencimiento:
1. La fecha contable de la cuota hija (Transaccion.fecha) se adelanta a la fecha del pago,
   saliendo de Próximos y sumando inmediatamente en Egresos (Transacciones / definiciones_service).
2. Cuota.fecha_vencimiento queda intacto en el vencimiento real del resumen.
3. No se modifica la fecha de cuotas de resúmenes futuros ni se duplica el gasto con el pago.
4. Al eliminar el pago, Transaccion.fecha se restaura exactamente a Cuota.fecha_vencimiento.
5. Si el pago es posterior al vencimiento, Transaccion.fecha no se corre hacia adelante.
6. Confirmar un pago de resumen pendiente por IA también adelanta la fecha contable.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import uuid
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.services import (
    definiciones_service,
    historial_service,
    pago_resumen_service,
    transaccion_service,
)


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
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

    import sqlite3
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(JSONB._compiler_dispatcher, "specs"):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture(name="db", scope="function")
def db_fixture():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()


def _crear_escenario_cuotas(
    db: Session,
    venc_actual: date = date(2026, 12, 11),
    venc_siguiente: date = date(2027, 1, 11),
):
    u = Usuario(
        id=uuid4(),
        email=f"adelanto_{uuid4().hex[:6]}@argentum.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    db.add(u)

    b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Banco Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("500000.00"),
        saldo_actual=Decimal("500000.00"),
        es_efectivo=False,
        es_inversion=False,
    )
    db.add(b)

    cat_banco = Categoria(id=uuid4(), nombre="Banco", tipo=TipoCategoria.EGRESO)
    cat_compras = Categoria(id=uuid4(), nombre="Compras", tipo=TipoCategoria.EGRESO)
    db.add_all([cat_banco, cat_compras])
    db.flush()

    sub_tc = Subcategoria(
        id=uuid4(),
        categoria_id=cat_banco.id,
        nombre="Tarjeta de crédito",
        orden=1,
        es_sistema=True,
    )
    db.add(sub_tc)

    t = TarjetaCredito(
        id=uuid4(),
        usuario_id=u.id,
        billetera_id=b.id,
        nombre="Visa 4242",
        red=RedTarjeta.VISA,
        moneda=Moneda.ARS,
        dia_cierre=29,
        dia_vencimiento=11,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(t)
    db.flush()

    tx_padre = Transaccion(
        id=uuid4(),
        usuario_id=u.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("200000.00"),
        moneda=Moneda.ARS,
        fecha=date(2026, 11, 20),
        descripcion="Zapatillas",
        categoria_id=cat_compras.id,
        metodo_pago=MetodoPago.CREDITO,
        billetera_id=b.id,
        tarjeta_id=t.id,
        es_padre_cuotas=True,
        es_cuota_hija=False,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    db.add(tx_padre)
    db.flush()

    grupo = GrupoCuotas(
        id=uuid4(),
        usuario_id=u.id,
        transaccion_padre_id=tx_padre.id,
        tarjeta_id=t.id,
        descripcion="Zapatillas",
        monto_total=Decimal("200000.00"),
        total_financiado=Decimal("200000.00"),
        cantidad_cuotas=2,
        moneda=Moneda.ARS,
        primer_vencimiento=venc_actual,
    )
    db.add(grupo)
    db.flush()
    tx_padre.grupo_cuotas_id = grupo.id

    tx_hija_1 = Transaccion(
        id=uuid4(),
        usuario_id=u.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("100000.00"),
        moneda=Moneda.ARS,
        fecha=venc_actual,
        descripcion="Zapatillas (Cuota 1/2)",
        categoria_id=cat_compras.id,
        metodo_pago=MetodoPago.CREDITO,
        billetera_id=b.id,
        tarjeta_id=t.id,
        es_padre_cuotas=False,
        es_cuota_hija=True,
        grupo_cuotas_id=grupo.id,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
    )
    tx_hija_2 = Transaccion(
        id=uuid4(),
        usuario_id=u.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("100000.00"),
        moneda=Moneda.ARS,
        fecha=venc_siguiente,
        descripcion="Zapatillas (Cuota 2/2)",
        categoria_id=cat_compras.id,
        metodo_pago=MetodoPago.CREDITO,
        billetera_id=b.id,
        tarjeta_id=t.id,
        es_padre_cuotas=False,
        es_cuota_hija=True,
        grupo_cuotas_id=grupo.id,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
    )
    db.add_all([tx_hija_1, tx_hija_2])
    db.flush()

    c1 = Cuota(
        id=uuid4(),
        grupo_id=grupo.id,
        transaccion_id=tx_hija_1.id,
        numero_cuota=1,
        monto_proyectado=Decimal("100000.00"),
        fecha_vencimiento=venc_actual,
        pagada=False,
    )
    c2 = Cuota(
        id=uuid4(),
        grupo_id=grupo.id,
        transaccion_id=tx_hija_2.id,
        numero_cuota=2,
        monto_proyectado=Decimal("100000.00"),
        fecha_vencimiento=venc_siguiente,
        pagada=False,
    )
    db.add_all([c1, c2])
    db.commit()

    return {
        "usuario": u,
        "billetera": b,
        "tarjeta": t,
        "cat_banco": cat_banco,
        "sub_tc": sub_tc,
        "cuota_1": c1,
        "cuota_2": c2,
        "tx_hija_1": tx_hija_1,
        "tx_hija_2": tx_hija_2,
        "venc_actual": venc_actual,
        "venc_siguiente": venc_siguiente,
    }


def test_pago_adelantado_cuenta_cuotas_en_fecha_de_pago_y_revierte_al_borrar(db: Session):
    esc = _crear_escenario_cuotas(db)
    hoy_pago = date(2026, 12, 8)
    venc = esc["venc_actual"]

    # 1. Antes de pagar (hoy = 08/12): la cuota 1 vence el 11/12 -> está en Próximos y gastos ARS == 0
    hist_antes = historial_service.listar_movimientos(
        db=db,
        usuario_id=esc["usuario"].id,
        modo="general",
        fecha_desde=date(2026, 12, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=hoy_pago,
    )
    assert hist_antes.totales["ARS"].gastos == Decimal("0.00")
    assert len(hist_antes.proximos) == 1
    assert hist_antes.proximos[0].id == f"transaccion:{esc['tx_hija_1'].id}"

    # 2. Se adelanta el pago del resumen el 08/12 (3 días antes del vencimiento del 11/12)
    tx_pago = pago_resumen_service.pagar_resumen_tarjeta(
        db=db,
        usuario_id=esc["usuario"].id,
        tarjeta_id=esc["tarjeta"].id,
        fecha_pago=hoy_pago,
        fecha_resumen=venc,
        moneda=Moneda.ARS,
        billetera_id=esc["billetera"].id,
    )

    db.refresh(esc["cuota_1"])
    db.refresh(esc["tx_hija_1"])
    db.refresh(esc["cuota_2"])
    db.refresh(esc["tx_hija_2"])

    # La cuota 1 conserva su fecha_vencimiento real (11/12), pero su transacción pasa a 08/12
    assert esc["cuota_1"].pagada is True
    assert esc["cuota_1"].transaccion_pago_id == tx_pago.id
    assert esc["cuota_1"].fecha_vencimiento == venc
    assert esc["tx_hija_1"].fecha == hoy_pago

    # La cuota 2 (resumen siguiente) NO se toca
    assert esc["cuota_2"].pagada is False
    assert esc["tx_hija_2"].fecha == esc["venc_siguiente"]

    # En Transacciones (hoy = 08/12): sale de Próximos y suma $100.000 una sola vez (sin duplicar con el pago)
    hist_despues = historial_service.listar_movimientos(
        db=db,
        usuario_id=esc["usuario"].id,
        modo="general",
        fecha_desde=date(2026, 12, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=hoy_pago,
    )
    assert hist_despues.totales["ARS"].gastos == Decimal("100000.00")
    assert len(hist_despues.proximos) == 0

    item_pago = next(m for m in hist_despues.items if m.id == f"transaccion:{tx_pago.id}")
    item_cuota = next(m for m in hist_despues.items if m.id == f"transaccion:{esc['tx_hija_1'].id}")
    assert item_pago.cuenta_como == "nada"
    assert item_cuota.cuenta_como == "gasto"
    assert item_cuota.fecha == hoy_pago

    # Paridad exacta con definiciones_service.condicion_gasto (usada por Dashboard / Análisis / Presupuestos)
    suma_sql = db.execute(
        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
            definiciones_service.condicion_gasto(
                esc["usuario"].id,
                desde=date(2026, 12, 1),
                hasta=date(2026, 12, 31),
                moneda=Moneda.ARS,
                hoy=hoy_pago,
            )
        )
    ).scalar()
    assert Decimal(str(suma_sql)) == Decimal("100000.00")

    # 3. Al eliminar el pago, la cuota vuelve a impaga y su Transaccion.fecha vuelve al 11/12
    transaccion_service.eliminar_transaccion(db, esc["usuario"].id, tx_pago.id)

    db.refresh(esc["cuota_1"])
    db.refresh(esc["tx_hija_1"])
    assert esc["cuota_1"].pagada is False
    assert esc["cuota_1"].transaccion_pago_id is None
    assert esc["tx_hija_1"].fecha == venc

    hist_revertido = historial_service.listar_movimientos(
        db=db,
        usuario_id=esc["usuario"].id,
        modo="general",
        fecha_desde=date(2026, 12, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=hoy_pago,
    )
    assert hist_revertido.totales["ARS"].gastos == Decimal("0.00")
    assert len(hist_revertido.proximos) == 1


def test_pago_posterior_al_vencimiento_no_mueve_fecha_de_cuota(db: Session):
    esc = _crear_escenario_cuotas(db)
    venc = esc["venc_actual"]
    fecha_tardia = date(2026, 12, 15)

    pago_resumen_service.pagar_resumen_tarjeta(
        db=db,
        usuario_id=esc["usuario"].id,
        tarjeta_id=esc["tarjeta"].id,
        fecha_pago=fecha_tardia,
        fecha_resumen=venc,
        moneda=Moneda.ARS,
        billetera_id=esc["billetera"].id,
    )

    db.refresh(esc["cuota_1"])
    db.refresh(esc["tx_hija_1"])
    assert esc["cuota_1"].pagada is True
    assert esc["cuota_1"].fecha_vencimiento == venc
    # Como se pagó después del vencimiento, la cuota ya había caído el 11/12 y no se corre al 15/12
    assert esc["tx_hija_1"].fecha == venc


def test_confirmar_pago_ia_adelantado_adelanta_fecha_de_cuota(db: Session):
    esc = _crear_escenario_cuotas(db)
    fecha_pago = date(2026, 12, 8)
    venc = esc["venc_actual"]

    tx_ia = Transaccion(
        id=uuid4(),
        usuario_id=esc["usuario"].id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("100000.00"),
        moneda=Moneda.ARS,
        fecha=fecha_pago,
        descripcion="Pago resumen 4242",
        categoria_id=esc["cat_banco"].id,
        subcategoria_id=esc["sub_tc"].id,
        metodo_pago=MetodoPago.DEBITO,
        billetera_id=esc["billetera"].id,
        tarjeta_id=esc["tarjeta"].id,
        pago_resumen_vencimiento=venc,
        origen=OrigenTransaccion.IA_WPP,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
    )
    db.add(tx_ia)
    db.commit()

    transaccion_service.confirmar_transaccion_ia(db, esc["usuario"].id, tx_ia.id)

    db.refresh(esc["cuota_1"])
    db.refresh(esc["tx_hija_1"])
    assert esc["cuota_1"].pagada is True
    assert esc["cuota_1"].fecha_vencimiento == venc
    assert esc["tx_hija_1"].fecha == fecha_pago
