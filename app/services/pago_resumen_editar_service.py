"""
Edición de pagos del resumen de tarjeta de crédito y manejo de su diferencia vinculada.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, joinedload

from app.models.categoria import Categoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import EstadoVerificacionTransaccion, MetodoPago, Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import PagoResumenRead, TransaccionUpdate
from app.services import pago_resumen_service, transaccion_service
from app.services.saldo_billetera_service import bloquear_billeteras


def _pagos_posteriores(
    db: Session,
    pago: Transaccion,
    tarjeta_id: UUID | None,
) -> set[UUID]:
    """Devuelve los IDs de pagos confirmados de resúmenes posteriores de la misma tarjeta y moneda."""
    venc = pago.pago_resumen_vencimiento
    if tarjeta_id is None or venc is None:
        return set()

    moneda_pago = pago.moneda_original if pago.moneda_original is not None else pago.moneda
    pagos_con_cuotas = {
        row[0]
        for row in db.query(Cuota.transaccion_pago_id)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta_id,
            Cuota.transaccion_pago_id.is_not(None),
        )
        .all()
    }
    cond_tarjeta = (
        or_(
            Transaccion.tarjeta_id == tarjeta_id,
            and_(
                Transaccion.tarjeta_id.is_(None),
                Transaccion.id.in_(pagos_con_cuotas),
            ),
        )
        if pagos_con_cuotas
        else Transaccion.tarjeta_id == tarjeta_id
    )
    filas = (
        db.query(Transaccion.id)
        .filter(
            Transaccion.usuario_id == pago.usuario_id,
            Transaccion.pago_resumen_vencimiento > venc,
            or_(
                Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
                Transaccion.estado_verificacion.is_(None),
            ),
            or_(
                Transaccion.moneda_original == moneda_pago,
                and_(
                    Transaccion.moneda_original.is_(None),
                    Transaccion.moneda == moneda_pago,
                ),
            ),
            cond_tarjeta,
        )
        .all()
    )
    return {row[0] for row in filas}


def rehacer_pago_editado(
    db: Session,
    pago: Transaccion,
    buscar_lugar: bool,
) -> Decimal:
    """
    Deshace el pago editado y los que dependían de él, y los vuelve a aplicar.
    Si sobra y buscar_lugar es True, intenta hacer lugar rehaciendo también los pagos posteriores.
    Con buscar_lugar devuelve todo lo que está de más: lo que sobró y lo que queda a favor por devoluciones.
    """
    tarjeta_id = pago_resumen_service.tarjeta_del_pago(db, pago)
    sin_tocar = pago_resumen_service.devoluciones_a_favor(db, tarjeta_id)
    otros = pago_resumen_service.deshacer_pago_resumen(db, pago)
    pago_resumen_service._reabrir_cuotas(db, {pago.id})
    db.flush()
    sobra = pago_resumen_service.reaplicar_pagos(db, [pago, *otros], tarjeta_id, sin_tocar=sin_tocar)
    if sobra > Decimal("0") and buscar_lugar:
        posteriores = _pagos_posteriores(db, pago, tarjeta_id)
        if posteriores:
            # Incluye los pagos del primer intento por si alguno quedó sin vínculos al sobrar
            tambien = posteriores | {p.id for p in otros}
            otros = pago_resumen_service.deshacer_pago_resumen(db, pago, tambien=tambien)
            pago_resumen_service._reabrir_cuotas(db, {pago.id})
            db.flush()
            sobra = pago_resumen_service.reaplicar_pagos(db, [pago, *otros], tarjeta_id, sin_tocar=sin_tocar)
    venc = pago.pago_resumen_vencimiento
    if (
        buscar_lugar
        and tarjeta_id is not None
        and venc is not None
    ):
        tarjeta = db.get(TarjetaCredito, tarjeta_id)
        if tarjeta is not None:
            # Las devoluciones a favor también cuentan para no pagar por encima de lo debido
            moneda_pago = pago.moneda_original if pago.moneda_original is not None else pago.moneda
            pendiente = pago_resumen_service._pendiente_hasta(db, tarjeta, moneda_pago, venc)
            if pendiente.total < Decimal("0"):
                sobra -= pendiente.total
    return sobra


def cambiar_fecha_pago(db: Session, pago: Transaccion) -> None:
    """Actualiza la fecha contable de las cuotas pagadas cuando cambia la fecha del pago."""
    cuotas = (
        db.query(Cuota)
        .options(joinedload(Cuota.transaccion), joinedload(Cuota.grupo))
        .filter(Cuota.transaccion_pago_id == pago.id)
        .all()
    )
    for cuota in cuotas:
        tx_hija = getattr(cuota, "transaccion", None)
        if (
            tx_hija is not None
            and isinstance(cuota.fecha_vencimiento, date)
            and getattr(tx_hija, "fecha", None) != cuota.fecha_vencimiento
        ):
            tx_hija.fecha = cuota.fecha_vencimiento
        pago_resumen_service._fechar_cuota_pagada(db, cuota, pago.fecha)


def diferencias_del_pago(db: Session, pago: Transaccion) -> list[Transaccion]:
    """Devuelve las diferencias vinculadas a un pago del resumen, ordenadas por creación."""
    if pago.pago_resumen_vencimiento is None or pago.moneda_original is not None:
        return []
    return (
        db.query(Transaccion)
        .filter(Transaccion.pago_origen_id == pago.id)
        .order_by(Transaccion.fecha_creacion.asc())
        .all()
    )


def tipo_de_diferencia(db: Session, dif: Transaccion) -> str:
    """Identifica el tipo de diferencia según la categoría y subcategoría guardadas."""
    if dif.categoria_id is not None and dif.subcategoria_id is not None:
        cat = db.get(Categoria, dif.categoria_id)
        if cat is not None and cat.nombre.lower() == "banco":
            sub = db.get(Subcategoria, dif.subcategoria_id)
            if sub is not None:
                nombre_sub = sub.nombre.lower()
                if nombre_sub == "intereses":
                    return "intereses"
                if nombre_sub == "impuestos":
                    return "cargos_banco"
    return "compras_no_cargadas"


def repartir_monto(
    db: Session,
    pago: Transaccion,
    monto_viejo: Decimal,
    cambio_moneda: bool,
) -> Decimal:
    """
    Aplica el pago editado sobre la deuda y devuelve lo que sobra como diferencia nueva.
    Espera pago.monto en el monto intentado y db.flush() ya hecho.
    """
    intentado = Decimal(pago.monto)
    monto_viejo = Decimal(monto_viejo)
    sube = cambio_moneda or intentado > monto_viejo
    if not sube:
        rehacer_pago_editado(db, pago, buscar_lugar=False)
        return Decimal("0")

    # Medir cuánto sobra dentro de un SAVEPOINT para volver atrás si supera la deuda
    punto = db.begin_nested()
    pago.monto = intentado
    db.flush()
    sobra = rehacer_pago_editado(db, pago, buscar_lugar=True)
    if sobra <= Decimal("0"):
        punto.commit()
        return Decimal("0")
    punto.rollback()

    # Si no cambió de moneda, medir cuánto sobraba ya antes (no se corrige acá)
    if not cambio_moneda:
        punto_antes = db.begin_nested()
        pago.monto = monto_viejo
        db.flush()
        sobra_antes = rehacer_pago_editado(db, pago, buscar_lugar=True)
        punto_antes.rollback()
    else:
        sobra_antes = Decimal("0")

    tope = intentado if cambio_moneda else intentado - monto_viejo
    extra = max(Decimal("0"), min(sobra - sobra_antes, tope))
    pago.monto = intentado - extra
    if pago.monto <= Decimal("0"):
        moneda_str = pago.moneda.value if hasattr(pago.moneda, "value") else str(pago.moneda)
        nom_moneda = "dólares" if moneda_str == "USD" else "pesos"
        raise HTTPException(status_code=400, detail=f"No hay nada por pagar en {nom_moneda}.")

    db.flush()
    if cambio_moneda or pago.monto != monto_viejo:
        rehacer_pago_editado(db, pago, buscar_lugar=True)
    return extra


@dataclass
class EdicionPago:
    """Estado previo del pago del resumen antes de aplicar la edición."""

    diferencias: list[Transaccion]
    diferencia_base: Decimal
    monto: Decimal
    moneda: Moneda
    fecha: date
    billetera_id: UUID
    metodo_pago: MetodoPago | None


def preparar_edicion(
    db: Session,
    pago: Transaccion,
    data: TransaccionUpdate,
) -> EdicionPago:
    """Traduce el pedido de edición del pago y guarda los datos viejos antes de cambiar nada."""
    difs = diferencias_del_pago(db, pago)
    dif_vieja = sum((Decimal(d.monto) for d in difs), Decimal("0"))
    diferencia_base = dif_vieja
    monto_actual = Decimal(pago.monto)
    cambio_moneda = data.moneda is not None and data.moneda != pago.moneda

    if pago.moneda_original is not None:
        if data.monto_total_pago is not None:
            data.monto = data.monto_total_pago
        diferencia_base = Decimal("0")
    elif cambio_moneda:
        if data.monto_total_pago is not None:
            total = data.monto_total_pago
        else:
            base = data.monto if data.monto is not None else monto_actual
            total = base + dif_vieja
        data.monto = total
        diferencia_base = Decimal("0")
    elif data.monto_total_pago is not None:
        if data.monto_total_pago == monto_actual + dif_vieja:
            data.monto = monto_actual
        else:
            data.monto = data.monto_total_pago
            diferencia_base = Decimal("0")

    return EdicionPago(
        diferencias=difs,
        diferencia_base=diferencia_base,
        monto=monto_actual,
        moneda=pago.moneda,
        fecha=pago.fecha,
        billetera_id=pago.billetera_id,
        metodo_pago=pago.metodo_pago,
    )


def ajustar_diferencia(
    db: Session,
    usuario_id: UUID,
    pago: Transaccion,
    edicion: EdicionPago,
    extra: Decimal,
    data: TransaccionUpdate,
) -> None:
    """Crea, actualiza o borra el movimiento de diferencia vinculado al pago editado."""
    if pago.moneda_original is not None:
        return

    monto = edicion.diferencia_base + extra
    if monto <= Decimal("0"):
        for dif in edicion.diferencias:
            transaccion_service.eliminar_transaccion(db, usuario_id, dif.id, commit=False)
        return

    tarjeta_id = pago_resumen_service.tarjeta_del_pago(db, pago)

    if not edicion.diferencias:
        tarjeta = db.get(TarjetaCredito, tarjeta_id) if tarjeta_id is not None else None
        pago_resumen_service.registrar_diferencia(
            db,
            usuario_id,
            pago,
            tarjeta,
            monto,
            data.diferencia_tipo or "cargos_banco",
            data.diferencia_categoria_id,
            data.diferencia_subcategoria_id,
        )
        return

    # Si había más de una, queda la primera por el total y se borran las demás
    dif = edicion.diferencias[0]
    for otra_dif in edicion.diferencias[1:]:
        transaccion_service.eliminar_transaccion(db, usuario_id, otra_dif.id, commit=False)

    cambio_tipo = False
    if data.diferencia_tipo is not None:
        tipo_actual = tipo_de_diferencia(db, dif)
        if data.diferencia_tipo != tipo_actual:
            cambio_tipo = True
        elif data.diferencia_tipo == "compras_no_cargadas":
            if (
                data.diferencia_categoria_id != dif.categoria_id
                or data.diferencia_subcategoria_id != dif.subcategoria_id
            ):
                cambio_tipo = True

    if cambio_tipo:
        transaccion_service.eliminar_transaccion(db, usuario_id, dif.id, commit=False)
        tarjeta = db.get(TarjetaCredito, tarjeta_id) if tarjeta_id is not None else None
        pago_resumen_service.registrar_diferencia(
            db,
            usuario_id,
            pago,
            tarjeta,
            monto,
            data.diferencia_tipo,
            data.diferencia_categoria_id,
            data.diferencia_subcategoria_id,
        )
        return

    # Conserva id y descripción: actualiza solo los campos que cambiaron
    cambios: dict = {}
    if Decimal(dif.monto) != monto:
        cambios["monto"] = monto
    if pago.moneda != edicion.moneda and dif.moneda != pago.moneda:
        cambios["moneda"] = pago.moneda
    if pago.billetera_id != edicion.billetera_id and dif.billetera_id == edicion.billetera_id:
        cambios["billetera_id"] = pago.billetera_id
    if pago.fecha != edicion.fecha and dif.fecha == edicion.fecha:
        cambios["fecha"] = pago.fecha
    if (
        pago.metodo_pago != edicion.metodo_pago
        and dif.metodo_pago == edicion.metodo_pago
        and pago.metodo_pago is not None
        and pago.metodo_pago != MetodoPago.CREDITO
    ):
        cambios["metodo_pago"] = pago.metodo_pago

    if cambios:
        transaccion_service.actualizar_transaccion(
            db, usuario_id, dif.id, TransaccionUpdate(**cambios), commit=False
        )


def ver_pago(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    monto_total: Decimal | None = None,
    moneda: Moneda | None = None,
) -> PagoResumenRead:
    """Devuelve el total y la diferencia del pago, o calcula cómo quedaría sin guardar cambios."""
    pago = transaccion_service.obtener_transaccion(db, usuario_id, transaccion_id)
    if pago.pago_resumen_vencimiento is None:
        raise HTTPException(status_code=400, detail="Ese movimiento no es un pago de tarjeta.")

    if monto_total is None:
        difs = diferencias_del_pago(db, pago)
        dif_monto = sum((Decimal(d.monto) for d in difs), Decimal("0"))
        primera = difs[0] if difs else None
        return PagoResumenRead(
            monto_total=Decimal(pago.monto) + dif_monto,
            moneda=pago.moneda,
            diferencia_monto=dif_monto,
            diferencia_tipo=tipo_de_diferencia(db, primera) if primera is not None else None,
            diferencia_categoria_id=primera.categoria_id if primera is not None else None,
            diferencia_subcategoria_id=primera.subcategoria_id if primera is not None else None,
        )

    moneda_pedida = moneda if moneda is not None else pago.moneda
    if (
        pago.estado_verificacion == EstadoVerificacionTransaccion.PENDIENTE
        or pago.moneda_original is not None
    ):
        return PagoResumenRead(
            monto_total=monto_total,
            moneda=moneda_pedida,
            diferencia_monto=Decimal("0"),
            diferencia_tipo=None,
            diferencia_categoria_id=None,
            diferencia_subcategoria_id=None,
        )

    try:
        bloquear_billeteras(db, [pago.billetera_id], usuario_id)
        data = TransaccionUpdate(monto_total_pago=monto_total, moneda=moneda)
        edicion = preparar_edicion(db, pago, data)
        primera = edicion.diferencias[0] if edicion.diferencias else None
        tipo_previo = tipo_de_diferencia(db, primera) if primera is not None else None
        cat_previa = primera.categoria_id if primera is not None else None
        subcat_previa = primera.subcategoria_id if primera is not None else None

        if data.monto is not None:
            pago.monto = data.monto
        if data.moneda is not None:
            pago.moneda = data.moneda
        db.flush()

        cambio_monto = pago.monto != edicion.monto
        cambio_moneda = pago.moneda != edicion.moneda
        extra = Decimal("0")
        if cambio_monto or cambio_moneda:
            extra = repartir_monto(db, pago, edicion.monto, cambio_moneda)

        dif_monto = edicion.diferencia_base + extra
        moneda_resp = pago.moneda
        if dif_monto > Decimal("0"):
            dif_tipo = tipo_previo or "cargos_banco"
            dif_cat = cat_previa
            dif_subcat = subcat_previa
        else:
            dif_monto = Decimal("0")
            dif_tipo = None
            dif_cat = None
            dif_subcat = None

        return PagoResumenRead(
            monto_total=monto_total,
            moneda=moneda_resp,
            diferencia_monto=dif_monto,
            diferencia_tipo=dif_tipo,
            diferencia_categoria_id=dif_cat,
            diferencia_subcategoria_id=dif_subcat,
        )
    finally:
        db.rollback()
