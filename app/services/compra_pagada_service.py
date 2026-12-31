"""
Borrado de una compra con tarjeta que ya entró en uno o más pagos del resumen.

Permite medir qué pagos quedarían de más al borrar la compra y ajustarlos según lo
que la persona pagó en realidad.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import EstadoVerificacionTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import (
    EliminarCompraPayload,
    PagoQueSobra,
    PagosQueSobran,
    TransaccionUpdate,
)
from app.services import (
    pago_resumen_editar_service,
    pago_resumen_service,
    transaccion_service,
)
from app.services.bloqueo_tarjeta_service import bloquear_tarjetas_de_movimientos
from app.services.resumen_tarjeta_service import _tabla_saldo_arrastrado_existe
from app.services.saldo_billetera_service import bloquear_billeteras
from app.utils.cuotas import monto_efectivo_cuota_sql

TipoDiferencia = Literal["cargos_banco", "intereses", "compras_no_cargadas"]


@dataclass
class _Sobra:
    """Resumen de un pago que quedó por encima de lo debido al borrar una compra."""

    pago_id: UUID
    tarjeta_id: UUID
    tarjeta_nombre: str
    fecha: date
    vencimiento: date
    fecha_creacion: datetime | None
    moneda: Moneda
    es_pesificado: bool
    monto_total: Decimal
    necesario: Decimal
    en_pesos: Decimal | None
    diferencia_tipo: TipoDiferencia | None
    diferencia_categoria_id: UUID | None
    diferencia_subcategoria_id: UUID | None


def _clave_dt(dt: datetime | None) -> datetime:
    """Normaliza fecha_creacion para ordenar sin mezclar naive y aware."""
    if dt is None:
        return datetime.min
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _a_centavos(valor: Decimal) -> Decimal:
    """Redondea un importe a centavos con ROUND_HALF_UP."""
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _resolver_compra(db: Session, usuario_id: UUID, transaccion_id: UUID) -> Transaccion:
    """Si llega una cuota hija, devuelve su padre; si no, la transacción pedida."""
    tx = transaccion_service.obtener_transaccion(db, usuario_id, transaccion_id)
    if tx.es_cuota_hija and tx.grupo_cuotas_id is not None:
        grupo = db.get(GrupoCuotas, tx.grupo_cuotas_id)
        if grupo is not None and grupo.transaccion_padre_id is not None:
            padre = db.get(Transaccion, grupo.transaccion_padre_id)
            if padre is not None and padre.usuario_id == usuario_id:
                return padre
    return tx


def _sobrantes(db: Session, tarjeta_id: UUID) -> dict[UUID, Decimal]:
    """
    Calcula base - aplicado para cada pago de resumen confirmado (o nulo) de la tarjeta.
    Usa tres consultas agrupadas (cuotas, saldos bajados y saldos originados).
    """
    pagos = (
        db.query(Transaccion)
        .filter(
            Transaccion.tarjeta_id == tarjeta_id,
            Transaccion.pago_resumen_vencimiento.is_not(None),
            or_(
                Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
                Transaccion.estado_verificacion.is_(None),
            ),
        )
        .all()
    )
    if not pagos:
        return {}

    pagos_ids = [p.id for p in pagos]

    cuotas_por_pago = {
        pid: Decimal(str(total or 0))
        for pid, total in db.query(
            Cuota.transaccion_pago_id,
            func.coalesce(func.sum(monto_efectivo_cuota_sql()), Decimal("0")),
        )
        .filter(Cuota.transaccion_pago_id.in_(pagos_ids))
        .group_by(Cuota.transaccion_pago_id)
        .all()
    }

    bajado_por_pago: dict[UUID, Decimal] = {}
    originado_por_pago: dict[UUID, Decimal] = {}
    if _tabla_saldo_arrastrado_existe(db):
        bajado_por_pago = {
            pid: Decimal(str(total or 0))
            for pid, total in db.query(
                PagoSaldoArrastrado.transaccion_pago_id,
                func.coalesce(func.sum(PagoSaldoArrastrado.monto_aplicado), Decimal("0")),
            )
            .filter(PagoSaldoArrastrado.transaccion_pago_id.in_(pagos_ids))
            .group_by(PagoSaldoArrastrado.transaccion_pago_id)
            .all()
        }
        originado_por_pago = {
            pid: Decimal(str(total or 0))
            for pid, total in db.query(
                SaldoArrastradoTarjeta.transaccion_origen_id,
                func.coalesce(func.sum(SaldoArrastradoTarjeta.monto_inicial), Decimal("0")),
            )
            .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(pagos_ids))
            .group_by(SaldoArrastradoTarjeta.transaccion_origen_id)
            .all()
        }

    resultado: dict[UUID, Decimal] = {}
    for pago in pagos:
        base = (
            Decimal(str(pago.monto_original))
            if pago.moneda_original is not None
            else Decimal(str(pago.monto))
        )
        aplicado = (
            bajado_por_pago.get(pago.id, Decimal("0"))
            + cuotas_por_pago.get(pago.id, Decimal("0"))
            - originado_por_pago.get(pago.id, Decimal("0"))
        )
        resultado[pago.id] = base - aplicado
    return resultado


def _borrar_y_medir(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
) -> list[_Sobra]:
    """
    Borra la transacción (commit=False) y mide qué pagos del resumen pasaron a sobrar
    por esa baja. Nunca corrige un sobrante que ya existía antes.
    """
    bloquear_tarjetas_de_movimientos(db, usuario_id, [transaccion_id])
    compra = _resolver_compra(db, usuario_id, transaccion_id)
    es_compra_tarjeta = (
        compra.es_padre_cuotas
        and compra.tarjeta_id is not None
        and compra.reintegro_de_id is None
    )
    if not es_compra_tarjeta:
        transaccion_service.eliminar_transaccion(db, usuario_id, transaccion_id, commit=False)
        return []

    tarjeta_id = compra.tarjeta_id
    antes = _sobrantes(db, tarjeta_id)
    transaccion_service.eliminar_transaccion(db, usuario_id, transaccion_id, commit=False)
    db.expire_all()
    despues = _sobrantes(db, tarjeta_id)

    nuevos_sobrantes: dict[UUID, Decimal] = {}
    for pid, sobra_despues in despues.items():
        sobra_antes = antes.get(pid, Decimal("0"))
        if sobra_despues <= sobra_antes:
            continue
        nuevo = min(sobra_despues, sobra_despues - sobra_antes)
        if nuevo > Decimal("0"):
            nuevos_sobrantes[pid] = nuevo

    if not nuevos_sobrantes:
        return []

    tarjeta = db.get(TarjetaCredito, tarjeta_id)
    tarjeta_nombre = tarjeta.nombre if tarjeta is not None else ""
    pagos = (
        db.query(Transaccion)
        .filter(Transaccion.id.in_(nuevos_sobrantes.keys()))
        .all()
    )

    sobras: list[_Sobra] = []
    for pago in pagos:
        nuevo = nuevos_sobrantes[pago.id]
        es_pesificado = pago.moneda_original is not None
        if es_pesificado:
            base = Decimal(str(pago.monto_original))
            monto_total = base
            moneda = pago.moneda_original
            en_pesos = Decimal(str(pago.monto))
            dif_tipo = None
            dif_cat = None
            dif_subcat = None
        else:
            base = Decimal(str(pago.monto))
            difs = pago_resumen_editar_service.diferencias_del_pago(db, pago)
            dif_monto = sum((Decimal(str(d.monto)) for d in difs), Decimal("0"))
            primera = difs[0] if difs else None
            monto_total = base + dif_monto
            moneda = pago.moneda
            en_pesos = None
            dif_tipo = (
                pago_resumen_editar_service.tipo_de_diferencia(db, primera)
                if primera is not None
                else None
            )
            dif_cat = primera.categoria_id if primera is not None else None
            dif_subcat = primera.subcategoria_id if primera is not None else None

        sobras.append(
            _Sobra(
                pago_id=pago.id,
                tarjeta_id=tarjeta_id,
                tarjeta_nombre=tarjeta_nombre,
                fecha=pago.fecha,
                vencimiento=pago.pago_resumen_vencimiento,
                fecha_creacion=pago.fecha_creacion,
                moneda=moneda,
                es_pesificado=es_pesificado,
                monto_total=monto_total,
                necesario=base - nuevo,
                en_pesos=en_pesos,
                diferencia_tipo=dif_tipo,
                diferencia_categoria_id=dif_cat,
                diferencia_subcategoria_id=dif_subcat,
            )
        )

    sobras.sort(key=lambda s: (s.vencimiento, _clave_dt(s.fecha_creacion)))
    return sobras


def _resolver_diferencia(
    data: EliminarCompraPayload,
    sobra: _Sobra,
) -> tuple[TipoDiferencia, UUID | None, UUID | None]:
    """Determina tipo, categoría y subcategoría para la diferencia que quede."""
    tipo: TipoDiferencia = data.diferencia_tipo or sobra.diferencia_tipo or "cargos_banco"
    if data.diferencia_tipo is not None:
        return tipo, data.diferencia_categoria_id, data.diferencia_subcategoria_id
    cat_id = (
        data.diferencia_categoria_id
        if data.diferencia_categoria_id is not None
        else sobra.diferencia_categoria_id
    )
    subcat_id = (
        data.diferencia_subcategoria_id
        if data.diferencia_subcategoria_id is not None
        else sobra.diferencia_subcategoria_id
    )
    return tipo, cat_id, subcat_id


def _bloquear_billeteras_operacion(
    db: Session,
    usuario_id: UUID,
    compra: Transaccion,
) -> None:
    """Bloquea juntas las billeteras de la compra, sus reintegros y los pagos de la tarjeta."""
    b_ids: list[UUID] = []
    if compra.billetera_id is not None:
        b_ids.append(compra.billetera_id)

    b_ids.extend(
        fila[0]
        for fila in db.query(Transaccion.billetera_id)
        .filter(Transaccion.reintegro_de_id == compra.id)
        .all()
        if fila[0] is not None
    )

    if compra.tarjeta_id is not None:
        pagos_ids = [
            fila[0]
            for fila in db.query(Transaccion.id)
            .filter(
                Transaccion.usuario_id == usuario_id,
                Transaccion.tarjeta_id == compra.tarjeta_id,
                Transaccion.pago_resumen_vencimiento.is_not(None),
            )
            .all()
        ]
        if pagos_ids:
            b_ids.extend(
                fila[0]
                for fila in db.query(Transaccion.billetera_id)
                .filter(
                    or_(
                        Transaccion.id.in_(pagos_ids),
                        Transaccion.pago_origen_id.in_(pagos_ids),
                    )
                )
                .all()
                if fila[0] is not None
            )

    if b_ids:
        bloquear_billeteras(db, b_ids, usuario_id)


def _corregir_pago_misma_moneda(
    db: Session,
    usuario_id: UUID,
    pago: Transaccion,
    tarjeta: TarjetaCredito | None,
    sobra: _Sobra,
    real: Decimal,
    data: EliminarCompraPayload,
) -> None:
    """Ajusta un pago hecho en la misma moneda que la deuda."""
    tipo, cat_id, subcat_id = _resolver_diferencia(data, sobra)
    necesario = sobra.necesario

    if necesario <= Decimal("0"):
        if real > Decimal("0"):
            dif_nueva = pago_resumen_service.registrar_diferencia(
                db, usuario_id, pago, tarjeta, real, tipo, cat_id, subcat_id
            )
            dif_nueva.pago_origen_id = None
            db.flush()
        transaccion_service.eliminar_transaccion(db, usuario_id, pago.id, commit=False)
        return

    if real == Decimal("0"):
        transaccion_service.eliminar_transaccion(db, usuario_id, pago.id, commit=False)
        return

    if real <= necesario:
        transaccion_service.actualizar_transaccion(
            db, usuario_id, pago.id, TransaccionUpdate(monto_total_pago=real), commit=False
        )
        return

    transaccion_service.actualizar_transaccion(
        db, usuario_id, pago.id, TransaccionUpdate(monto=necesario), commit=False
    )
    transaccion_service.actualizar_transaccion(
        db,
        usuario_id,
        pago.id,
        TransaccionUpdate(
            monto_total_pago=real,
            diferencia_tipo=tipo,
            diferencia_categoria_id=cat_id,
            diferencia_subcategoria_id=subcat_id,
        ),
        commit=False,
    )


def _corregir_pago_pesificado(
    db: Session,
    usuario_id: UUID,
    pago: Transaccion,
    tarjeta: TarjetaCredito | None,
    sobra: _Sobra,
    real: Decimal,
    data: EliminarCompraPayload,
) -> None:
    """Ajusta un pago en pesos de una deuda en dólares y sus percepciones vinculadas."""
    if real == Decimal("0"):
        transaccion_service.eliminar_transaccion(db, usuario_id, pago.id, commit=False)
        return

    tipo, cat_id, subcat_id = _resolver_diferencia(data, sobra)
    total = sobra.monto_total
    necesario = sobra.necesario
    pesos_orig = Decimal(str(pago.monto))

    def _pesos(x: Decimal) -> Decimal:
        return _a_centavos(pesos_orig * x / total)

    percepciones = (
        db.query(Transaccion)
        .filter(Transaccion.pago_origen_id == pago.id)
        .all()
    )

    if necesario <= Decimal("0"):
        monto_dif = _pesos(real)
        if monto_dif > Decimal("0"):
            dif_nueva = pago_resumen_service.registrar_diferencia(
                db, usuario_id, pago, tarjeta, monto_dif, tipo, cat_id, subcat_id
            )
            dif_nueva.pago_origen_id = None
            db.flush()
        for perc in percepciones:
            if real < total:
                nuevo_p = _a_centavos(Decimal(str(perc.monto)) * real / total)
                if nuevo_p > Decimal("0"):
                    transaccion_service.actualizar_transaccion(
                        db, usuario_id, perc.id, TransaccionUpdate(monto=nuevo_p), commit=False
                    )
                    perc.pago_origen_id = None
            else:
                perc.pago_origen_id = None
        db.flush()
        transaccion_service.eliminar_transaccion(db, usuario_id, pago.id, commit=False)
        return

    cubierto = min(real, necesario)
    transaccion_service.actualizar_transaccion(
        db,
        usuario_id,
        pago.id,
        TransaccionUpdate(monto=_pesos(cubierto), monto_original=cubierto),
        commit=False,
    )
    if real > necesario:
        dif_pesos = _pesos(real) - _pesos(necesario)
        if dif_pesos > Decimal("0"):
            pago_resumen_service.registrar_diferencia(
                db, usuario_id, pago, tarjeta, dif_pesos, tipo, cat_id, subcat_id
            )
    if real < total:
        for perc in percepciones:
            nuevo_p = _a_centavos(Decimal(str(perc.monto)) * real / total)
            if nuevo_p > Decimal("0"):
                transaccion_service.actualizar_transaccion(
                    db, usuario_id, perc.id, TransaccionUpdate(monto=nuevo_p), commit=False
                )
            else:
                transaccion_service.eliminar_transaccion(
                    db, usuario_id, perc.id, commit=False
                )


def borrar_compra(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
) -> bool:
    """
    Borra una transacción sin hacer commit y devuelve True si algún pago
    del resumen de tarjeta quedó de más.
    """
    return bool(_borrar_y_medir(db, usuario_id, transaccion_id))


def pagos_que_sobran(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
) -> PagosQueSobran:
    """
    Devuelve los pagos del resumen que quedarían de más al borrar una compra.
    Siempre deshace los cambios con db.rollback() y no emite avisos.
    """
    try:
        sobras = _borrar_y_medir(db, usuario_id, transaccion_id)
        return PagosQueSobran(
            pagos=[
                PagoQueSobra(
                    pago_id=s.pago_id,
                    fecha=s.fecha,
                    vencimiento=s.vencimiento,
                    tarjeta_nombre=s.tarjeta_nombre,
                    moneda=s.moneda,
                    monto_total=s.monto_total,
                    monto_necesario=max(Decimal("0"), s.necesario),
                    en_pesos=s.en_pesos,
                    diferencia_tipo=s.diferencia_tipo,
                    diferencia_categoria_id=s.diferencia_categoria_id,
                    diferencia_subcategoria_id=s.diferencia_subcategoria_id,
                )
                for s in sobras
            ]
        )
    finally:
        db.rollback()


def eliminar_compra(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    data: EliminarCompraPayload,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> int:
    """
    Borra una compra y corrige cada pago del resumen que quedó de más según lo informado.
    Devuelve la cantidad de pagos corregidos.
    """
    bloquear_tarjetas_de_movimientos(db, usuario_id, [transaccion_id])
    compra = _resolver_compra(db, usuario_id, transaccion_id)
    _bloquear_billeteras_operacion(db, usuario_id, compra)

    punto = db.begin_nested()
    try:
        sobras = _borrar_y_medir(db, usuario_id, transaccion_id)

        reales_por_pago: dict[UUID, Decimal] = {
            p.pago_id: Decimal(str(p.monto_total)) for p in data.pagos
        }
        for sobra in sobras:
            if sobra.pago_id not in reales_por_pago:
                raise HTTPException(
                    status_code=400,
                    detail="Decinos cuánto pagaste en realidad.",
                )
            real = reales_por_pago[sobra.pago_id]
            if real > sobra.monto_total:
                raise HTTPException(
                    status_code=400,
                    detail="No puede ser más que lo que figura pagado.",
                )
            if real > max(Decimal("0"), sobra.necesario):
                tipo_ef, cat_ef, _ = _resolver_diferencia(data, sobra)
                if tipo_ef == "compras_no_cargadas" and cat_ef is None:
                    raise HTTPException(
                        status_code=400,
                        detail="Elegí la categoría de las compras que no cargaste.",
                    )
        punto.commit()
    except Exception:
        punto.rollback()
        db.expire_all()
        raise

    try:
        for sobra in sobras:
            pago = db.get(Transaccion, sobra.pago_id)
            if pago is None:
                continue
            tarjeta = db.get(TarjetaCredito, sobra.tarjeta_id)
            real = reales_por_pago[sobra.pago_id]
            if sobra.es_pesificado:
                _corregir_pago_pesificado(db, usuario_id, pago, tarjeta, sobra, real, data)
            else:
                _corregir_pago_misma_moneda(db, usuario_id, pago, tarjeta, sobra, real, data)
    except Exception:
        if commit:
            db.rollback()
        raise

    if commit:
        db.commit()
    else:
        db.flush()
    return len(sobras)
