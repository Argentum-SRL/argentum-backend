# -*- coding: utf-8 -*-
"""
Pruebas de contrato commit=False en PostgreSQL (TC.1 a TC.8 — fase_j4a_reglas_unicas).
Cada una de las 8 operaciones con clave de idempotencia nunca hace commit con commit=False,
deja visible el cambio en la misma sesión y revierte completamente con db.rollback().
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.ajuste_saldo import AjusteSaldo
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.meta import EstadoMeta, Meta
from app.models.movimiento_meta import MovimientoMeta, TipoMovimientoMeta
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda, Usuario
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    ajuste_saldo_service,
    cuotas_service,
    meta_service,
    pago_resumen_service,
    que_es_plata_service,
    rendimiento_billetera_service,
    transaccion_service,
    transferencia_service,
)
from tests.pg.conftest import (
    crear_categoria,
    crear_fixture_a,
    crear_fixture_b,
    crear_tarjeta_para_billetera,
    fijar_hoy,
)

HOY_CONTRATO = date(2026, 11, 20)


def _prohibir_commit(monkeypatch, db: Session) -> None:
    """Reemplaza db.commit para fallar inmediatamente si la operación hace commit."""

    def _fallar_commit(*args, **kwargs):
        raise AssertionError("commit con commit=False")

    monkeypatch.setattr(db, "commit", _fallar_commit)


def test_tc1_crear_transaccion_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.1: crear_transaccion (egreso 5.000 en Fixture A) con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Fixture A TC1")
    cat = crear_categoria(db, "General TC1")

    saldo_antes = b_a.saldo_actual
    filas_antes = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()

    _prohibir_commit(monkeypatch, db)
    data = TransaccionCreate(
        monto=Decimal("5000.00"),
        tipo=TipoTransaccion.EGRESO,
        moneda=Moneda.ARS,
        descripcion="Compra TC1",
        fecha=HOY_CONTRATO,
        billetera_id=b_a.id,
        categoria_id=cat.id,
        metodo_pago=MetodoPago.DEBITO,
    )
    tx = transaccion_service.crear_transaccion(db, usuario_test.id, data, commit=False)

    assert db.get(Transaccion, tx.id) is not None
    filas_en_sesion = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()
    assert filas_en_sesion == filas_antes + 1

    db.rollback()
    db.refresh(b_a)
    filas_despues = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()
    assert filas_despues == filas_antes
    assert b_a.saldo_actual == saldo_antes


def test_tc2_crear_transferencia_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.2: crear_transferencia con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Origen TC2")
    b_b = crear_fixture_b(db, usuario_test.id, HOY_CONTRATO, "Destino TC2")

    saldo_a_antes = b_a.saldo_actual
    saldo_b_antes = b_b.saldo_actual
    filas_antes = db.execute(
        select(func.count(TransferenciaInterna.id)).where(
            TransferenciaInterna.usuario_id == usuario_test.id
        )
    ).scalar_one()

    _prohibir_commit(monkeypatch, db)
    data = TransferenciaInternaCreate(
        billetera_origen_id=b_a.id,
        billetera_destino_id=b_b.id,
        monto=Decimal("4000.00"),
        moneda=Moneda.ARS,
        fecha=HOY_CONTRATO,
    )
    tr = transferencia_service.crear_transferencia(db, usuario_test.id, data, commit=False)

    assert db.get(TransferenciaInterna, tr.id) is not None
    filas_en_sesion = db.execute(
        select(func.count(TransferenciaInterna.id)).where(
            TransferenciaInterna.usuario_id == usuario_test.id
        )
    ).scalar_one()
    assert filas_en_sesion == filas_antes + 1

    db.rollback()
    db.refresh(b_a)
    db.refresh(b_b)
    filas_despues = db.execute(
        select(func.count(TransferenciaInterna.id)).where(
            TransferenciaInterna.usuario_id == usuario_test.id
        )
    ).scalar_one()
    assert filas_despues == filas_antes
    assert b_a.saldo_actual == saldo_a_antes
    assert b_b.saldo_actual == saldo_b_antes


def test_tc3_meta_registrar_movimiento_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.3: meta_service.registrar_movimiento (aporte) con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Fixture A TC3")
    meta = Meta(
        id=uuid.uuid4(),
        usuario_id=usuario_test.id,
        nombre="Meta TC3",
        monto_objetivo=Decimal("50000.00"),
        monto_actual=Decimal("0.00"),
        moneda=Moneda.ARS,
        estado=EstadoMeta.ACTIVA,
        fecha_creacion=datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc),
    )
    db.add(meta)
    db.commit()

    saldo_antes = b_a.saldo_actual
    filas_antes = db.execute(
        select(func.count(MovimientoMeta.id)).where(MovimientoMeta.meta_id == meta.id)
    ).scalar_one()

    _prohibir_commit(monkeypatch, db)
    data = MovimientoMetaCreate(
        tipo=TipoMovimientoMeta.APORTE,
        monto=Decimal("3000.00"),
        moneda_movimiento=Moneda.ARS,
        billetera_id=b_a.id,
        fecha=HOY_CONTRATO,
    )
    mov = meta_service.registrar_movimiento(
        db, usuario_test.id, meta.id, data, commit=False
    )

    assert db.get(MovimientoMeta, mov.id) is not None
    filas_en_sesion = db.execute(
        select(func.count(MovimientoMeta.id)).where(MovimientoMeta.meta_id == meta.id)
    ).scalar_one()
    assert filas_en_sesion == filas_antes + 1

    db.rollback()
    db.refresh(b_a)
    filas_despues = db.execute(
        select(func.count(MovimientoMeta.id)).where(MovimientoMeta.meta_id == meta.id)
    ).scalar_one()
    assert filas_despues == filas_antes
    assert b_a.saldo_actual == saldo_antes


def test_tc4_pagar_resumen_tarjeta_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.4: pago_resumen_service.pagar_resumen_tarjeta con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Fixture A TC4")
    cat = crear_categoria(db, "General TC4")
    crear_categoria(db, "Banco")
    tarjeta = crear_tarjeta_para_billetera(db, usuario_test.id, b_a.id, "Visa TC4")

    compra = TransaccionCreate(
        monto=Decimal("10000.00"),
        tipo=TipoTransaccion.EGRESO,
        moneda=Moneda.ARS,
        descripcion="Compra crédito TC4",
        fecha=HOY_CONTRATO - timedelta(days=2),
        billetera_id=b_a.id,
        tarjeta_id=tarjeta.id,
        categoria_id=cat.id,
        metodo_pago=MetodoPago.CREDITO,
    )
    transaccion_service.crear_transaccion(db, usuario_test.id, compra, commit=True)

    cuota = db.execute(
        select(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .where(GrupoCuotas.tarjeta_id == tarjeta.id)
    ).scalar_one()
    fecha_venc = cuota.fecha_vencimiento

    db.refresh(b_a)
    saldo_antes = b_a.saldo_actual
    filas_antes = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()

    _prohibir_commit(monkeypatch, db)
    pago_resumen_service.pagar_resumen_tarjeta(
        db,
        usuario_test.id,
        tarjeta.id,
        fecha_pago=HOY_CONTRATO,
        fecha_resumen=fecha_venc,
        monto=Decimal("10000.00"),
        moneda=Moneda.ARS,
        billetera_id=b_a.id,
        commit=False,
    )

    filas_en_sesion = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()
    assert filas_en_sesion == filas_antes + 1

    db.rollback()
    db.refresh(b_a)
    filas_despues = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()
    assert filas_despues == filas_antes
    assert b_a.saldo_actual == saldo_antes


def test_tc5_prepagar_grupo_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.5: cuotas_service.prepagar_grupo con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Fixture A TC5")
    cat = crear_categoria(db, "General TC5")
    tarjeta = crear_tarjeta_para_billetera(db, usuario_test.id, b_a.id, "Visa TC5")

    compra_cuotas = TransaccionCreate(
        monto=Decimal("3000.00"),
        tipo=TipoTransaccion.EGRESO,
        moneda=Moneda.ARS,
        descripcion="Plan 3 cuotas TC5",
        fecha=HOY_CONTRATO,
        billetera_id=b_a.id,
        tarjeta_id=tarjeta.id,
        categoria_id=cat.id,
        metodo_pago=MetodoPago.CREDITO,
        info_cuotas=InfoCuotas(
            cantidad_cuotas=3,
            cuota_inicial=1,
            monto_total=Decimal("3000.00"),
            tiene_interes=False,
        ),
    )
    tx_padre = transaccion_service.crear_transaccion(
        db, usuario_test.id, compra_cuotas, commit=True
    )
    assert tx_padre.grupo_cuotas_id is not None
    grupo_id = tx_padre.grupo_cuotas_id

    db.refresh(b_a)
    saldo_antes = b_a.saldo_actual
    filas_antes = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()

    _prohibir_commit(monkeypatch, db)
    grupo = cuotas_service.prepagar_grupo(
        db, grupo_id, usuario_test.id, b_a.id, cat.id, commit=False
    )

    assert grupo.estado == EstadoGrupoCuotas.COMPLETADO
    filas_en_sesion = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()
    assert filas_en_sesion == filas_antes + 1

    db.rollback()
    db.refresh(b_a)
    filas_despues = db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_test.id)
    ).scalar_one()
    assert filas_despues == filas_antes
    assert b_a.saldo_actual == saldo_antes


def test_tc6_confirmar_rendimiento_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.6: rendimiento_billetera_service.confirmar_rendimiento con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Fixture A TC6")

    saldo_antes = b_a.saldo_actual
    filas_antes = db.execute(
        select(func.count(RendimientoBilletera.id)).where(
            RendimientoBilletera.billetera_id == b_a.id
        )
    ).scalar_one()

    _prohibir_commit(monkeypatch, db)
    rendimiento_billetera_service.confirmar_rendimiento(
        db,
        usuario_test.id,
        b_a.id,
        monto=Decimal("500.00"),
        fecha=datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc),
        commit=False,
    )

    filas_en_sesion = db.execute(
        select(func.count(RendimientoBilletera.id)).where(
            RendimientoBilletera.billetera_id == b_a.id
        )
    ).scalar_one()
    assert filas_en_sesion == filas_antes + 1

    db.rollback()
    db.refresh(b_a)
    filas_despues = db.execute(
        select(func.count(RendimientoBilletera.id)).where(
            RendimientoBilletera.billetera_id == b_a.id
        )
    ).scalar_one()
    assert filas_despues == filas_antes
    assert b_a.saldo_actual == saldo_antes


def test_tc7_registrar_control_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.7: ajuste_saldo_service.registrar_control con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Fixture A TC7")

    saldo_antes = b_a.saldo_actual
    filas_antes = db.execute(
        select(func.count(AjusteSaldo.id)).where(AjusteSaldo.billetera_id == b_a.id)
    ).scalar_one()

    _prohibir_commit(monkeypatch, db)
    ajuste_saldo_service.registrar_control(
        db,
        usuario_test.id,
        b_a.id,
        saldo_declarado=Decimal("260000.00"),
        commit=False,
    )

    filas_en_sesion = db.execute(
        select(func.count(AjusteSaldo.id)).where(AjusteSaldo.billetera_id == b_a.id)
    ).scalar_one()
    assert filas_en_sesion == filas_antes + 1

    db.rollback()
    db.refresh(b_a)
    filas_despues = db.execute(
        select(func.count(AjusteSaldo.id)).where(AjusteSaldo.billetera_id == b_a.id)
    ).scalar_one()
    assert filas_despues == filas_antes
    assert b_a.saldo_actual == saldo_antes


def test_tc8_que_es_plata_responder_sin_commit(
    db: Session, usuario_test: Usuario, monkeypatch
) -> None:
    """TC.8: que_es_plata_service.responder con commit=False."""
    fijar_hoy(monkeypatch, HOY_CONTRATO)
    b_a = crear_fixture_a(db, usuario_test.id, HOY_CONTRATO, "Fixture A TC8")
    cat = crear_categoria(db, "General TC8")

    gasto = transaccion_service.crear_transaccion(
        db,
        usuario_test.id,
        TransaccionCreate(
            monto=Decimal("20000.00"),
            tipo=TipoTransaccion.EGRESO,
            moneda=Moneda.ARS,
            descripcion="Asado TC8",
            fecha=HOY_CONTRATO,
            billetera_id=b_a.id,
            categoria_id=cat.id,
            metodo_pago=MetodoPago.DEBITO,
        ),
        commit=True,
    )
    cobro = transaccion_service.crear_transaccion(
        db,
        usuario_test.id,
        TransaccionCreate(
            monto=Decimal("10000.00"),
            tipo=TipoTransaccion.INGRESO,
            moneda=Moneda.ARS,
            descripcion="Transferencia amigo TC8",
            fecha=HOY_CONTRATO,
            billetera_id=b_a.id,
            categoria_id=cat.id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
        ),
        commit=True,
    )

    db.refresh(b_a)
    saldo_antes = b_a.saldo_actual
    espejos_antes = db.execute(
        select(func.count(Transaccion.id)).where(
            Transaccion.reintegro_de_id == gasto.id
        )
    ).scalar_one()
    assert espejos_antes == 0

    _prohibir_commit(monkeypatch, db)
    tx_res = que_es_plata_service.responder(
        db,
        usuario_test.id,
        cobro.id,
        opcion="parte_de_gasto",
        gasto_id=gasto.id,
        commit=False,
    )

    assert tx_res.reintegro_de_id == gasto.id
    espejos_en_sesion = db.execute(
        select(func.count(Transaccion.id)).where(
            Transaccion.reintegro_de_id == gasto.id
        )
    ).scalar_one()
    assert espejos_en_sesion == 1

    db.rollback()
    db.refresh(b_a)
    espejos_despues = db.execute(
        select(func.count(Transaccion.id)).where(
            Transaccion.reintegro_de_id == gasto.id
        )
    ).scalar_one()
    assert espejos_despues == espejos_antes
    assert b_a.saldo_actual == saldo_antes
