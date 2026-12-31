"""Candado por tarjeta: pagar el resumen y cambiar una compra de esa tarjeta van de a uno. Orden fijo para no trabarse: grupo de división, tarjetas (por id), billeteras, movimientos."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import ParticipanteDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import Transaccion


def _a_uuid(valor: Any) -> UUID | None:
    if valor is None:
        return None
    if isinstance(valor, UUID):
        return valor
    try:
        return UUID(str(valor))
    except (ValueError, TypeError):
        # Se ignora: si el identificador no tiene formato UUID válido, no puede coincidir en la tabla.
        return None


def _uuids(ids: Iterable[Any]) -> list[UUID]:
    vistos: set[UUID] = set()
    for item in ids:
        u = _a_uuid(item)
        if u is not None:
            vistos.add(u)
    return sorted(vistos)


def bloquear_tarjeta(
    db: Session,
    usuario_id: UUID | str,
    tarjeta_id: UUID | str,
) -> TarjetaCredito | None:
    """Bloquea una tarjeta del usuario antes de pagar el resumen o cambiar sus compras."""
    u_id = _a_uuid(usuario_id)
    t_id = _a_uuid(tarjeta_id)
    if u_id is None or t_id is None:
        return None
    db.flush()
    # key_share=True (FOR NO KEY UPDATE) para no frenar a quien carga una compra nueva, que solo apunta a la tarjeta.
    return (
        db.query(TarjetaCredito)
        .filter(TarjetaCredito.id == t_id, TarjetaCredito.usuario_id == u_id)
        .populate_existing()
        .with_for_update(key_share=True)
        .first()
    )


def bloquear_tarjetas_de_movimientos(
    db: Session,
    usuario_id: UUID | str,
    ids: Iterable[Any],
) -> list[TarjetaCredito]:
    """Bloquea en una consulta ordenada por id las tarjetas del usuario usadas en esos movimientos."""
    u_id = _a_uuid(usuario_id)
    mov_ids = _uuids(ids)
    if u_id is None or not mov_ids:
        return []
    db.flush()
    tarjetas_ids = select(Transaccion.tarjeta_id).where(
        Transaccion.usuario_id == u_id,
        Transaccion.id.in_(mov_ids),
        Transaccion.tarjeta_id.is_not(None),
    )
    # key_share=True (FOR NO KEY UPDATE) para no frenar a quien carga una compra nueva, que solo apunta a la tarjeta.
    return list(
        db.execute(
            select(TarjetaCredito)
            .where(
                TarjetaCredito.usuario_id == u_id,
                TarjetaCredito.id.in_(tarjetas_ids),
            )
            .order_by(TarjetaCredito.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )


def bloquear_tarjeta_de_compra_en_cuotas(
    db: Session,
    usuario_id: UUID | str,
    grupo_cuotas_id: UUID | str,
) -> TarjetaCredito | None:
    """Bloquea la tarjeta del usuario asociada a una compra en cuotas."""
    u_id = _a_uuid(usuario_id)
    g_id = _a_uuid(grupo_cuotas_id)
    if u_id is None or g_id is None:
        return None
    db.flush()
    tarjeta_id_sub = select(GrupoCuotas.tarjeta_id).where(
        GrupoCuotas.id == g_id,
        GrupoCuotas.usuario_id == u_id,
        GrupoCuotas.tarjeta_id.is_not(None),
    )
    # key_share=True (FOR NO KEY UPDATE) para no frenar a quien carga una compra nueva, que solo apunta a la tarjeta.
    return db.execute(
        select(TarjetaCredito)
        .where(
            TarjetaCredito.usuario_id == u_id,
            TarjetaCredito.id.in_(tarjeta_id_sub),
        )
        .order_by(TarjetaCredito.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def bloquear_tarjetas_del_grupo(
    db: Session,
    grupo_id: UUID | str,
) -> list[TarjetaCredito]:
    """
    Bloquea en una consulta ordenada por id todas las tarjetas de las personas con cuenta de ese
    grupo de división (activas o no). Al editar se puede cambiar de tarjeta y al restaurar vuelve
    una que ya no está anotada.
    """
    g_id = _a_uuid(grupo_id)
    if g_id is None:
        return []
    db.flush()
    usuarios_grupo = select(ParticipanteDivision.usuario_id).where(
        ParticipanteDivision.grupo_id == g_id,
        ParticipanteDivision.usuario_id.is_not(None),
    )
    # key_share=True (FOR NO KEY UPDATE) para no frenar a quien carga una compra nueva, que solo apunta a la tarjeta.
    return list(
        db.execute(
            select(TarjetaCredito)
            .where(TarjetaCredito.usuario_id.in_(usuarios_grupo))
            .order_by(TarjetaCredito.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
