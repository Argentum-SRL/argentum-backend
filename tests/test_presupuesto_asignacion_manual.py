# -*- coding: utf-8 -*-
"""
Pruebas de presupuestos híbridos (asignación manual y exclusión por transacción):
1. Crear y actualizar presupuesto sin categorías (100% manual).
2. Asignar manualmente un gasto de otra categoría a un presupuesto (automático o manual):
   - Cuenta en el presupuesto asignado (uso_periodo, resumen, Excel, GET /presupuestos/{id}/transacciones).
   - NO cuenta en otro presupuesto automático que coincida por categoría (override limpio).
3. Excluir explícitamente un gasto de presupuestos (excluir_presupuestos=True):
   - No suma en ningún presupuesto ni dispara alertas aunque coincida su categoría.
4. Crédito en 1 pago + reintegro heredan presupuesto_id y excluir_presupuestos en cuota hija y espejos.
5. Editar la asignación/exclusión en una transacción actualiza el cálculo, espejos y alertas.
6. Eliminar un presupuesto limpia presupuesto_id en sus transacciones sin errores de FK.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.presupuesto import (
    PeriodoPresupuestoTipo,
    RenovacionPresupuesto,
)
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    MetodoPago,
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
from app.schemas.presupuesto import (
    PresupuestoCategoriaInput,
    PresupuestoCreate,
    PresupuestoUpdate,
)
from app.schemas.transaccion import InfoCuotas, TransaccionCreate, TransaccionUpdate
from app.services import (
    dias_habiles_service,
    pago_resumen_service,
    presupuesto_service,
    presupuestos_excel_datos,
    reintegro_service,
    transaccion_service,
)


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
def entorno(db: Session, monkeypatch):
    hoy = date(2026, 11, 15)
    monkeypatch.setattr("app.utils.fecha.hoy_argentina", lambda: hoy)
    monkeypatch.setattr("app.services.presupuesto_service.hoy_argentina", lambda: hoy)
    monkeypatch.setattr("app.services.presupuesto_resumen_service.hoy_argentina", lambda: hoy)

    u = Usuario(
        id=uuid4(),
        email="hibrido@test.com",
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

    cat_alim = Categoria(
        id=uuid4(),
        nombre="Alimentación",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    cat_transp = Categoria(
        id=uuid4(),
        nombre="Transporte",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    cat_banco = Categoria(
        id=uuid4(),
        nombre="Banco",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    db.add_all([cat_alim, cat_transp, cat_banco])
    db.flush()

    sub_super = Subcategoria(id=uuid4(), categoria_id=cat_alim.id, nombre="Supermercado")
    sub_nafta = Subcategoria(id=uuid4(), categoria_id=cat_transp.id, nombre="Combustible")
    sub_tc = Subcategoria(id=uuid4(), categoria_id=cat_banco.id, nombre="Tarjeta de crédito")
    db.add_all([sub_super, sub_nafta, sub_tc])
    db.commit()

    return {
        "hoy": hoy,
        "usuario": u,
        "billetera": b,
        "tarjeta": t,
        "cat_alim": cat_alim,
        "cat_transp": cat_transp,
        "sub_super": sub_super,
        "sub_nafta": sub_nafta,
    }


def test_presupuesto_manual_asignacion_y_exclusion(db: Session, entorno):
    hoy = entorno["hoy"]
    u = entorno["usuario"]
    b = entorno["billetera"]
    cat_alim = entorno["cat_alim"]
    cat_transp = entorno["cat_transp"]
    sub_super = entorno["sub_super"]
    sub_nafta = entorno["sub_nafta"]

    # 1. Presupuesto automático de Supermercado
    presu_super = presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Súper",
            monto=Decimal("100000.00"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[PresupuestoCategoriaInput(categoria_id=cat_alim.id, subcategoria_id=sub_super.id)],
        ),
    )

    # 2. Presupuesto 100% manual (sin categorías) para un viaje
    presu_viaje = presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Viaje a Córdoba",
            monto=Decimal("80000.00"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[],
        ),
    )
    assert presu_viaje.categorias == []

    # 3. Gasto normal de Supermercado ($20.000) -> entra automáticamente en "Súper"
    tx_auto = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("20000.00"),
            moneda=Moneda.ARS,
            fecha=hoy,
            descripcion="Compra semanal",
            categoria_id=cat_alim.id,
            subcategoria_id=sub_super.id,
            metodo_pago=MetodoPago.DEBITO,
            billetera_id=b.id,
        ),
    )

    # 4. Gasto de Supermercado ($35.000) asignado manualmente a "Viaje a Córdoba":
    #    entra SOLO en "Viaje a Córdoba", NO en "Súper"
    tx_viaje_super = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("35000.00"),
            moneda=Moneda.ARS,
            fecha=hoy,
            descripcion="Compras para la cabaña",
            categoria_id=cat_alim.id,
            subcategoria_id=sub_super.id,
            metodo_pago=MetodoPago.DEBITO,
            billetera_id=b.id,
            presupuesto_id=presu_viaje.id,
        ),
    )

    # 5. Gasto de Combustible ($35.000) asignado manualmente a "Viaje a Córdoba"
    #    (total viaje = 70.000 -> 87.5% -> dispara alerta 80%!)
    tx_viaje_nafta = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("35000.00"),
            moneda=Moneda.ARS,
            fecha=hoy,
            descripcion="Nafta ruta",
            categoria_id=cat_transp.id,
            subcategoria_id=sub_nafta.id,
            metodo_pago=MetodoPago.DEBITO,
            billetera_id=b.id,
            presupuesto_id=presu_viaje.id,
        ),
    )

    # 6. Gasto de Supermercado ($50.000) excluido de presupuestos
    tx_excluido = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("50000.00"),
            moneda=Moneda.ARS,
            fecha=hoy,
            descripcion="Asado cumple (no cuenta)",
            categoria_id=cat_alim.id,
            subcategoria_id=sub_super.id,
            metodo_pago=MetodoPago.DEBITO,
            billetera_id=b.id,
            excluir_presupuestos=True,
        ),
    )

    # Verificar uso_actual de ambos presupuestos
    _, uso_super = presupuesto_service.uso_actual(db, presu_super, hoy=hoy)
    _, uso_viaje = presupuesto_service.uso_actual(db, presu_viaje, hoy=hoy)
    assert uso_super.mostrado == Decimal("20000.00")
    assert uso_viaje.mostrado == Decimal("70000.00")

    # Verificar listar_transacciones_presupuesto (endpoint GET /presupuestos/{id}/transacciones)
    txs_super = presupuesto_service.listar_transacciones_presupuesto(db, u.id, presu_super.id, hoy=hoy)
    txs_viaje = presupuesto_service.listar_transacciones_presupuesto(db, u.id, presu_viaje.id, hoy=hoy)
    assert {t.id for t in txs_super} == {tx_auto.id}
    assert {t.id for t in txs_viaje} == {tx_viaje_super.id, tx_viaje_nafta.id}
    assert tx_excluido.id not in {t.id for t in txs_super}

    # Verificar resumen superior de presupuestos (20k + 70k = 90k; excluidos no suman)
    resumen = presupuesto_service.obtener_resumen_presupuestos(db, u.id, hoy=hoy)
    assert resumen["cantidad_cobro_a_cobro"] == 2
    assert resumen["gastado"] == [{"moneda": "ARS", "monto": Decimal("90000.00")}]
    assert resumen["en_riesgo"] == 1  # Viaje al 87.5%

    # Verificar alerta 80% disparada para "Viaje a Córdoba"
    notifs = db.execute(
        select(Notificacion).where(
            Notificacion.usuario_id == u.id,
            Notificacion.tipo == TipoNotificacion.PRESUPUESTO_LIMITE,
            Notificacion.entidad_id == presu_viaje.id,
        )
    ).scalars().all()
    assert len(notifs) == 1

    # Verificar Excel incluye "Asignación manual" para el presupuesto sin categorías
    datos_excel = presupuestos_excel_datos.armar_datos_excel(db, u, "12", hoy)
    assert datos_excel is not None
    fila_viaje = next(
        p for p in datos_excel.ciclos[-1].presupuestos if p.nombre == "Viaje a Córdoba"
    )
    assert fila_viaje.incluye == "Asignación manual"
    assert fila_viaje.gastado == Decimal("70000.00")

    # Editar tx_excluido: pasar a automático -> ahora "Súper" suma 20k + 50k = 70k
    transaccion_service.actualizar_transaccion(
        db,
        u.id,
        tx_excluido.id,
        TransaccionUpdate(excluir_presupuestos=False, presupuesto_id=None),
    )
    _, uso_super_post = presupuesto_service.uso_actual(db, presu_super, hoy=hoy)
    assert uso_super_post.mostrado == Decimal("70000.00")

    # Eliminar presu_viaje -> limpia presupuesto_id en sus transacciones sin error
    presupuesto_service.eliminar_presupuesto(db, u.id, presu_viaje.id)
    db.refresh(tx_viaje_super)
    assert tx_viaje_super.presupuesto_id is None


def test_credito_1_cuota_y_reintegro_heredan_presupuesto_asignado(db: Session, entorno):
    hoy = entorno["hoy"]
    u = entorno["usuario"]
    b = entorno["billetera"]
    t = entorno["tarjeta"]
    cat_alim = entorno["cat_alim"]
    sub_super = entorno["sub_super"]

    presu_evento = presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Fiesta",
            monto=Decimal("100000.00"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[],
        ),
    )

    # Compra en 1 cuota con tarjeta el 10/11 (vence 10/12), asignada a "Fiesta"
    compra = transaccion_service.crear_transaccion(
        db,
        u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("60000.00"),
            moneda=Moneda.ARS,
            fecha=date(2026, 11, 10),
            descripcion="Bebidas fiesta",
            categoria_id=cat_alim.id,
            subcategoria_id=sub_super.id,
            metodo_pago=MetodoPago.CREDITO,
            billetera_id=b.id,
            tarjeta_id=t.id,
            presupuesto_id=presu_evento.id,
            info_cuotas=InfoCuotas(cantidad_cuotas=1, monto_total=Decimal("60000.00")),
        ),
    )

    # Reintegro de $15.000 sobre esa compra -> debe heredar presupuesto_id = presu_evento.id
    reintegro_service.registrar_o_actualizar_reintegro(
        db=db,
        usuario_id=u.id,
        transaccion_id=compra.id,
        monto=Decimal("15000.00"),
        recibido=True,
        fecha_recibido=date(2026, 11, 12),
    )

    # Adelantamos el pago del resumen el 15/11 -> ambas cuotas hijas pasan al 15/11
    pago_resumen_service.pagar_resumen_tarjeta(
        db=db,
        usuario_id=u.id,
        tarjeta_id=t.id,
        fecha_pago=hoy,
        billetera_id=b.id,
        fecha_resumen=date(2026, 12, 10),
    )

    _, uso = presupuesto_service.uso_actual(db, presu_evento, hoy=hoy)
    assert uso.mostrado == Decimal("45000.00")


def test_presupuesto_inexistente_devuelve_404_y_update_sin_categorias_ok(db: Session, entorno):
    u = entorno["usuario"]
    b = entorno["billetera"]
    cat_alim = entorno["cat_alim"]

    with pytest.raises(HTTPException) as exc:
        transaccion_service.crear_transaccion(
            db,
            u.id,
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO,
                monto=Decimal("1000.00"),
                moneda=Moneda.ARS,
                fecha=entorno["hoy"],
                descripcion="Test",
                categoria_id=cat_alim.id,
                metodo_pago=MetodoPago.DEBITO,
                billetera_id=b.id,
                presupuesto_id=uuid4(),
            ),
        )
    assert exc.value.status_code == 404

    p = presupuesto_service.crear_presupuesto(
        db,
        u.id,
        PresupuestoCreate(
            nombre="Con cat luego manual",
            monto=Decimal("50000.00"),
            moneda=Moneda.ARS,
            periodo=PeriodoPresupuestoTipo.MENSUAL,
            renovacion=RenovacionPresupuesto.AUTOMATICA,
            categorias=[PresupuestoCategoriaInput(categoria_id=cat_alim.id)],
        ),
    )
    p_upd = presupuesto_service.actualizar_presupuesto(
        db, u.id, p.id, PresupuestoUpdate(categorias=[])
    )
    assert p_upd.categorias == []
