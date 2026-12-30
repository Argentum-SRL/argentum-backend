"""
Pagos del resumen de tarjeta cuando se borra o se cancela una compra que ya habían pagado.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.transaccion import Transaccion
from app.services import (
    deuda_apartada_service,
    pago_resumen_editar_service,
    pago_resumen_service,
)
from app.utils.cuotas import monto_efectivo_cuota


@dataclass
class _PagosSueltos:
    """Pagos de una tarjeta ya deshechos, listos para volver a aplicarse sin la compra."""

    tarjeta_id: UUID
    pagos: list[Transaccion]
    sin_tocar: set[UUID]


def _cuotas_pagadas_en_resumen(db: Session, compra: Transaccion) -> list[Cuota]:
    """Cuotas de la compra y de sus reintegros que ya entraron en un pago del resumen."""
    return (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .join(Transaccion, GrupoCuotas.transaccion_padre_id == Transaccion.id)
        .options(joinedload(Cuota.transaccion))
        .filter(
            Cuota.transaccion_pago_id.is_not(None),
            or_(Transaccion.id == compra.id, Transaccion.reintegro_de_id == compra.id),
        )
        .all()
    )


def _pagos_de_resumen(db: Session, ids: set[UUID]) -> dict[UUID, Transaccion]:
    """De esos ids, los que siguen existiendo como pagos de un resumen."""
    pagos = db.query(Transaccion).filter(
        Transaccion.id.in_(ids), Transaccion.pago_resumen_vencimiento.is_not(None)
    ).all() if ids else []
    return {p.id: p for p in pagos}


def _pagos_a_rehacer(db: Session, cuotas: list[Cuota]) -> dict[UUID, Transaccion]:
    """
    De los pagos de esas cuotas, los que hay que volver a aplicar: el que pagó solo una parte del resumen
    (dejó un saldo que incluye la compra) y el que descontó más reintegro que compra.
    En un resumen pagado entero no cambia la deuda: lo que sobra del pago no se usa en otro resumen.
    """
    monto_por_pago: dict[UUID, Decimal] = {}
    for cuota in cuotas:
        monto_por_pago[cuota.transaccion_pago_id] = (
            monto_por_pago.get(cuota.transaccion_pago_id, Decimal("0")) + monto_efectivo_cuota(cuota)
        )
    en_parte = {
        fila[0]
        for fila in db.query(SaldoArrastradoTarjeta.transaccion_origen_id)
        .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(monto_por_pago))
        .all()
    }
    ids = {pago_id for pago_id, monto in monto_por_pago.items() if pago_id in en_parte or monto < Decimal("0")}
    return _pagos_de_resumen(db, ids)


def pagos_que_se_rehacen(db: Session, compra: Transaccion) -> set[UUID]:
    """
    Los pagos del resumen que se vuelven a aplicar al borrar la compra, con los que pagaron después
    lo que ellos dejaron: división los anota para rehacerlos también si la compra vuelve.
    """
    if not pago_resumen_service._tabla_saldo_arrastrado_existe(db):
        return set()
    db.flush()
    cuotas = _cuotas_pagadas_en_resumen(db, compra)
    pagos = set(_pagos_a_rehacer(db, cuotas)) if cuotas else set()
    nuevos = set(pagos)
    while nuevos:
        filas = (
            db.query(PagoSaldoArrastrado.transaccion_pago_id)
            .join(
                SaldoArrastradoTarjeta,
                PagoSaldoArrastrado.saldo_arrastrado_id == SaldoArrastradoTarjeta.id,
            )
            .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(nuevos))
            .all()
        )
        nuevos = {fila[0] for fila in filas} - pagos
        pagos |= nuevos
    return pagos


def soltar_pagos_de_compra(db: Session, compra: Transaccion) -> list[_PagosSueltos]:
    """
    Antes de borrar o cancelar una compra, deshace los pagos del resumen que la incluían y los que
    dependían de ellos. Después de sacar la compra se llama a reaplicar_pagos_sueltos. Nunca hace commit.
    """
    if not pago_resumen_service._tabla_saldo_arrastrado_existe(db):
        return []
    db.flush()
    cuotas = _cuotas_pagadas_en_resumen(db, compra)
    if not cuotas:
        return []
    return _soltar(db, _pagos_a_rehacer(db, cuotas))


def rehacer_pagos(db: Session, pagos_ids: set[UUID]) -> None:
    """
    Deshace esos pagos del resumen y los vuelve a aplicar con lo que la tarjeta tiene ahora: lo usa
    división al rehacer o quitar una compra que un pago en parte incluía. Nunca hace commit.
    """
    pagos = _pagos_de_resumen(db, pagos_ids)
    if pagos:
        db.flush()
        reaplicar_pagos_sueltos(db, _soltar(db, pagos))


def _soltar(db: Session, pagos: dict[UUID, Transaccion]) -> list[_PagosSueltos]:
    """Deshace los pagos y los que dependían de ellos, agrupados por tarjeta."""
    por_tarjeta: dict[UUID, list[Transaccion]] = {}
    for pago in pagos.values():
        tarjeta_id = pago_resumen_service.tarjeta_del_pago(db, pago)
        if tarjeta_id is not None:
            por_tarjeta.setdefault(tarjeta_id, []).append(pago)

    sueltos: list[_PagosSueltos] = []
    for tarjeta_id, propios in por_tarjeta.items():
        a_favor = pago_resumen_service.devoluciones_a_favor(db, tarjeta_id)
        apartada = deuda_apartada_service.deuda_apartada(db, tarjeta_id)
        primero, *resto = propios
        otros = pago_resumen_service.deshacer_pago_resumen(db, primero, tambien={p.id for p in resto})
        pago_resumen_service._reabrir_cuotas(db, {primero.id})
        sin_tocar = a_favor | deuda_apartada_service.sigue_apartada(db, apartada)
        sueltos.append(_PagosSueltos(tarjeta_id, [primero, *otros], sin_tocar))
    if sueltos:
        db.flush()
    return sueltos


def reaplicar_pagos_sueltos(db: Session, sueltos: list[_PagosSueltos]) -> None:
    """Vuelve a aplicar los pagos deshechos, ya sin la compra. No avisa del presupuesto: el gasto solo bajó."""
    for suelto in sueltos:
        db.flush()
        sobra = pago_resumen_service.reaplicar_pagos(
            db, suelto.pagos, suelto.tarjeta_id, sin_tocar=suelto.sin_tocar
        )
        if sobra > Decimal("0"):
            _hacer_lugar(db, suelto)


def _hacer_lugar(db: Session, suelto: _PagosSueltos) -> None:
    """
    Si un pago de un resumen posterior se cargó antes, ya cubrió lo que este pagaba y este parece sobrar
    aunque todavía se deba algo: se rehacen todos, del resumen más viejo al más nuevo.
    """
    primero = (
        db.query(Transaccion)
        .filter(Transaccion.id.in_([p.id for p in suelto.pagos]))
        .order_by(Transaccion.pago_resumen_vencimiento)
        .first()
    )
    posteriores = pago_resumen_editar_service._pagos_posteriores(db, primero, suelto.tarjeta_id)
    if not posteriores - {p.id for p in suelto.pagos}:
        return
    if pago_resumen_editar_service._pendiente_del_pago(db, primero, suelto.tarjeta_id) <= Decimal("0"):
        return
    otros = pago_resumen_service.deshacer_pago_resumen(
        db, primero, tambien=posteriores | {p.id for p in suelto.pagos}
    )
    pago_resumen_service._reabrir_cuotas(db, {primero.id})
    db.flush()
    pago_resumen_service.reaplicar_pagos(
        db, [primero, *otros], suelto.tarjeta_id, sin_tocar=suelto.sin_tocar
    )
