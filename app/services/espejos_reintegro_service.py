"""Los reintegros y partes de otros que restan en una compra, cargados todos juntos."""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.models.transaccion import Transaccion


def precargar_espejos_reintegro(
    db: Session,
    usuario_id: UUID,
    transacciones: list[Transaccion],
    todos_usuario: bool = False,
) -> None:
    """Precarga espejos_reintegro en 1 consulta para evitar lazy-load N+1."""
    if not transacciones:
        return
    if todos_usuario:
        filtro = Transaccion.reintegro_de_id.is_not(None)
    else:
        filtro = Transaccion.reintegro_de_id.in_([t.id for t in transacciones])
    espejos_rows = db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == usuario_id,
            filtro,
        )
    ).scalars().all()
    espejos_map: dict[UUID, list[Transaccion]] = {}
    for esp in espejos_rows:
        set_committed_value(esp, "espejos_reintegro", [])
        if esp.reintegro_de_id is not None:
            espejos_map.setdefault(esp.reintegro_de_id, []).append(esp)
    for tx_item in transacciones:
        set_committed_value(
            tx_item,
            "espejos_reintegro",
            espejos_map.get(tx_item.id, []),
        )
