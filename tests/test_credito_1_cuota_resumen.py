# -*- coding: utf-8 -*-
"""
Pruebas de unificación de compras con tarjeta de crédito en 1 cuota:
- No cuentan como egreso en el período de la compra sino en el vencimiento del resumen (Próximos hasta entonces).
- Si se adelanta el pago del resumen, pasan a contar inmediatamente en la fecha de pago (y revierten al borrar el pago).
- Se muestran limpias en el historial (sin sufijo "1/1", sin cuota_texto, con ícono de crédito y badge de reintegro del padre).
- En presupuestos, una compra en 1 pago no se clasifica como gasto fijo (condicion_fijo solo toma cantidad_cuotas > 1).
- Reintegro y cancelación/prepago en 1 pago no duplican ni pierden egresos.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto import (
    EstadoPresupuesto,
    PeriodoPresupuestoTipo,
    Presupuesto,
    RenovacionPresupuesto,
)
from app.models.presupuesto_categoria import PresupuestoCategoria
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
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
    Usuario,
)
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import (
    cuotas_service,
    dias_habiles_service,
    historial_service,
    pago_resumen_service,
    presupuesto_service,
    reintegro_service,
    transaccion_service,
)
from app.services.definiciones_service import condicion_gasto


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"


@compiles(PGUUID, "sqlite")
def _compile_pguuid_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture(autouse=True)
def _sqlite_compat(monkeypatch):
    orig = types.Uuid.bind_processor

    def _safe(self, dialect):
        proc = orig(self, dialect)
        if proc is None:
            return None

        def _p(val):
            if isinstance(val, str):
                try:
                    val = uuid.UUID(val)
                except Exception:
                    pass
            return proc(val)

        return _p

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe)
    monkeypatch.setattr(
        dias_habiles_service, "_get_feriados_cached_sync", lambda anio: []
    )
    import sqlite3

    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    yield


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def entorno(db: Session):
    u = Usuario(
        id=uuid4(),
        email="credito1cuota@test.com",
        nombre="Manuel",
        apellido="Test",
        password_hash="x",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
    )
    db.add(u)
    db.flush()

    b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("1000000.00"),
        saldo_actual=Decimal("1000000.00"),
        fecha_saldo=date(2026, 1, 1),
        es_inversion=False,
        estado=EstadoBilletera.ACTIVA,
    )
    db.add(b)
    db.flush()

    t = TarjetaCredito(
        id=uuid4(),
        usuario_id=u.id,
        billetera_id=b.id,
        nombre="Visa Galicia",
        red=RedTarjeta.VISA,
        dia_cierre=28,
        dia_vencimiento=10,
        limite_credito=Decimal("2000000.00"),
        moneda=Moneda.ARS,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(t)

    cat_banco = Categoria(
        id=uuid4(),
        nombre="Banco",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    cat_alim = Categoria(
        id=uuid4(),
        nombre="Alimentación",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    db.add_all([cat_banco, cat_alim])
    db.flush()

    sub_tc = Subcategoria(
        id=uuid4(), categoria_id=cat_banco.id, nombre="Tarjeta de crédito"
    )
    sub_super = Subcategoria(
        id=uuid4(), categoria_id=cat_alim.id, nombre="Supermercado"
    )
    db.add_all([sub_tc, sub_super])
    db.commit()

    return {
        "usuario": u,
        "billetera": b,
        "tarjeta": t,
        "cat_alim": cat_alim,
        "sub_super": sub_super,
    }


def test_1_cuota_credito_se_ve_el_dia_de_la_compra_y_cuenta_al_vencer_o_adelantar(
    db: Session, entorno, monkeypatch
):
    u = entorno["usuario"]
    b = entorno["billetera"]
    t = entorno["tarjeta"]
    cat = entorno["cat_alim"]
    sub = entorno["sub_super"]

    hoy_compra = date(2026, 11, 20)  # cierre 28/11 -> vence 10/12/2026
    monkeypatch.setattr("app.utils.fecha.hoy_argentina", lambda: hoy_compra)
    monkeypatch.setattr("app.services.presupuesto_service.hoy_argentina", lambda: hoy_compra)

    # Presupuesto en el ciclo actual (noviembre)
    presu = Presupuesto(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Súper",
        monto=Decimal("100000.00"),
        moneda=Moneda.ARS,
        periodo=PeriodoPresupuestoTipo.MENSUAL,
        renovacion=RenovacionPresupuesto.AUTOMATICA,
        estado=EstadoPresupuesto.ACTIVO,
        fecha_creacion=datetime.now(timezone.utc),
    )
    db.add(presu)
    db.flush()
    db.add(PresupuestoCategoria(presupuesto_id=presu.id, categoria_id=cat.id, subcategoria_id=sub.id))
    per_nov = PeriodoPresupuesto(
        id=uuid4(),
        presupuesto_id=presu.id,
        fecha_inicio=date(2026, 11, 1),
        fecha_fin=date(2026, 11, 30),
        monto_limite=Decimal("100000.00"),
    )
    db.add(per_nov)
    db.commit()

    compra = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("50000.00"),
            moneda=Moneda.ARS,
            fecha=hoy_compra,
            descripcion="Coto",
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            metodo_pago=MetodoPago.CREDITO,
            billetera_id=b.id,
            tarjeta_id=t.id,
            info_cuotas=InfoCuotas(cantidad_cuotas=1, monto_total=Decimal("50000.00")),
        ),
    )

    # 1. En noviembre (antes del 10/12): NO cuenta como egreso; se ve el día de la compra, sin sufijo "1/1"
    movs_nov = historial_service.listar_movimientos(
        db=db,
        usuario_id=u.id,
        modo="general",
        fecha_desde=date(2026, 11, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=hoy_compra,
    )
    assert movs_nov.total_items == 1 and movs_nov.proximos_total == 0
    assert movs_nov.totales["ARS"].gastos == Decimal("0.00")
    prox = movs_nov.items[0]
    assert prox.fecha == hoy_compra and prox.cuenta_como == "nada"
    assert prox.cuenta_el == date(2026, 12, 10)
    assert prox.titulo == "Coto"
    assert prox.descripcion == "Coto"
    assert prox.cuota_texto is None
    assert "credito" in prox.iconos

    # Tampoco suma al presupuesto de noviembre todavía
    uso_nov = presupuesto_service.uso_periodo(db, presu, per_nov, hoy=hoy_compra, usuario=u)
    assert uso_nov.mostrado == Decimal("0.00")

    # 2. Al llegar el 10/12 (vencimiento): SÍ cuenta en diciembre, y NO es gasto fijo
    movs_dic = historial_service.listar_movimientos(
        db=db,
        usuario_id=u.id,
        modo="general",
        fecha_desde=date(2026, 12, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=date(2026, 12, 10),
    )
    assert movs_dic.total_items == 1
    assert movs_dic.totales["ARS"].gastos == Decimal("50000.00")
    assert movs_dic.items[0].titulo == "Coto"
    assert movs_dic.items[0].cuota_texto is None

    fijo_dic = presupuesto_service.gasto_fijo_en_periodo(
        db, presu, date(2026, 12, 1), date(2026, 12, 31), hoy=date(2026, 12, 10), usuario=u
    )
    assert fijo_dic == Decimal("0.00")

    # 3. Si adelantamos el pago del resumen el 29/11: pasa a contar en noviembre inmediatamente
    fecha_pago = date(2026, 11, 29)
    monkeypatch.setattr("app.utils.fecha.hoy_argentina", lambda: fecha_pago)
    monkeypatch.setattr("app.services.presupuesto_service.hoy_argentina", lambda: fecha_pago)
    res_pago = pago_resumen_service.pagar_resumen_tarjeta(
        db=db,
        usuario_id=u.id,
        tarjeta_id=t.id,
        fecha_pago=fecha_pago,
        billetera_id=b.id,
        fecha_resumen=date(2026, 12, 10),
    )

    movs_adel = historial_service.listar_movimientos(
        db=db,
        usuario_id=u.id,
        modo="general",
        fecha_desde=date(2026, 11, 1),
        fecha_hasta=date(2026, 11, 30),
        hoy=fecha_pago,
    )
    assert movs_adel.totales["ARS"].gastos == Decimal("50000.00")
    assert movs_adel.proximos_total == 0
    uso_nov_adel = presupuesto_service.uso_periodo(db, presu, per_nov, hoy=fecha_pago, usuario=u)
    assert uso_nov_adel.mostrado == Decimal("50000.00")

    # 4. Si se borra el pago adelantado, la compra en 1 cuota vuelve a contar el 10/12 y se ve el día de la compra
    transaccion_service.eliminar_transaccion(db, u.id, res_pago.id)
    movs_rev = historial_service.listar_movimientos(
        db=db,
        usuario_id=u.id,
        modo="general",
        fecha_desde=date(2026, 11, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=fecha_pago,
    )
    assert movs_rev.totales["ARS"].gastos == Decimal("0.00")
    assert movs_rev.proximos_total == 0
    vuelta = next(m for m in movs_rev.items if m.titulo == "Coto")
    assert vuelta.fecha == hoy_compra and vuelta.cuenta_el == date(2026, 12, 10)
    assert compra.id is not None


def test_1_cuota_sin_descripcion_usa_subcategoria_y_propaga_badge_reintegro(
    db: Session, entorno
):
    u = entorno["usuario"]
    b = entorno["billetera"]
    t = entorno["tarjeta"]
    cat = entorno["cat_alim"]
    sub = entorno["sub_super"]

    compra = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("40000.00"),
            moneda=Moneda.ARS,
            fecha=date(2026, 11, 10),
            descripcion="",
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            metodo_pago=MetodoPago.CREDITO,
            billetera_id=b.id,
            tarjeta_id=t.id,
            info_cuotas=InfoCuotas(cantidad_cuotas=1, monto_total=Decimal("40000.00")),
        ),
    )

    # Registrar reintegro recibido de 10.000 el 12/11 (cae en el mismo resumen 10/12)
    reintegro_service.registrar_o_actualizar_reintegro(
        db=db,
        usuario_id=u.id,
        transaccion_id=compra.id,
        monto=Decimal("10000.00"),
        recibido=True,
        fecha_recibido=date(2026, 11, 12),
    )

    movs = historial_service.listar_movimientos(
        db=db,
        usuario_id=u.id,
        modo="general",
        fecha_desde=date(2026, 12, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=date(2026, 12, 10),
    )
    assert movs.totales["ARS"].gastos == Decimal("30000.00")
    assert movs.total_items == 2

    compra_item = next(m for m in movs.items if m.transaccion.reintegro_de_id is None)
    reint_item = next(m for m in movs.items if m.transaccion.reintegro_de_id is not None)

    assert compra_item.titulo == "Supermercado"
    assert compra_item.descripcion == "Supermercado"
    assert compra_item.cuota_texto is None
    assert compra_item.reintegro is not None
    assert compra_item.reintegro.estado == "recibido"
    assert compra_item.reintegro.monto == Decimal("10000.00")

    assert reint_item.titulo == "Supermercado"
    assert reint_item.cuota_texto is None
    assert reint_item.sentido == "entra"
    assert reint_item.monto == Decimal("10000.00")


def test_1_cuota_cancelar_grupo_no_deja_gasto_fantasma(db: Session, entorno):
    u = entorno["usuario"]
    b = entorno["billetera"]
    t = entorno["tarjeta"]
    cat = entorno["cat_alim"]
    sub = entorno["sub_super"]

    compra = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("25000.00"),
            moneda=Moneda.ARS,
            fecha=date(2026, 11, 10),
            descripcion="Compra cancelable",
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            metodo_pago=MetodoPago.CREDITO,
            billetera_id=b.id,
            tarjeta_id=t.id,
            info_cuotas=InfoCuotas(cantidad_cuotas=1, monto_total=Decimal("25000.00")),
        ),
    )

    cuotas_service.cancelar_grupo(db, compra.grupo_cuotas_id, u.id)

    total = sum(
        tx.monto
        for tx in db.execute(
            select(Transaccion).where(
                condicion_gasto(
                    u.id,
                    desde=date(2026, 11, 1),
                    hasta=date(2026, 12, 31),
                    hoy=date(2026, 12, 31),
                )
            )
        ).scalars().all()
    )
    assert total == Decimal("0.00")
