"""Candado por tarjeta: pagar el resumen y cambiar una compra de esa tarjeta van de a uno. Orden fijo para no trabarse: grupo de división, tarjetas (por id), billeteras, movimientos."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.tarjeta_credito import TarjetaCredito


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
