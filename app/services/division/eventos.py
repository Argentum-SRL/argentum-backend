"""
Historial de cambios de un grupo de división (7.14 D1).

Es el único lugar que crea EventoDivision. Nunca se edita ni se borra un evento.
Cada evento lleva una fecha estrictamente posterior a la del último evento del grupo para que el
historial tenga un orden único y estable.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.division import EventoDivision, GrupoDivision, ParticipanteDivision


def _siguiente_fecha(db: Session, grupo_id: UUID) -> datetime:
    """Hora UTC actual, o un microsegundo más que el último evento del grupo si no avanzó."""
    ahora = datetime.now(timezone.utc)
    ultimo = db.scalar(
        select(func.max(EventoDivision.fecha_creacion)).where(EventoDivision.grupo_id == grupo_id)
    )
    if ultimo is not None:
        if ultimo.tzinfo is None:
            ultimo = ultimo.replace(tzinfo=timezone.utc)
        if ahora <= ultimo:
            ahora = ultimo + timedelta(microseconds=1)
    return ahora


def anotar(
    db: Session,
    grupo: GrupoDivision,
    quien: Optional[ParticipanteDivision],
    tipo: str,
    entidad: str,
    entidad_id: Optional[UUID],
    antes: Optional[dict[str, Any]] = None,
    despues: Optional[dict[str, Any]] = None,
) -> EventoDivision:
    """Registra un evento en el historial del grupo. Hace flush y nunca commit."""
    datos: dict[str, Any] = {
        "grupo_id": grupo.id,
        "participante_id": quien.id if quien is not None else None,
        "tipo": tipo,
        "entidad": entidad,
        "entidad_id": entidad_id,
        "fecha_creacion": _siguiente_fecha(db, grupo.id),
    }
    if antes is not None:
        datos["antes"] = antes
    if despues is not None:
        datos["despues"] = despues
    evento = EventoDivision(**datos)
    db.add(evento)
    db.flush()
    return evento
