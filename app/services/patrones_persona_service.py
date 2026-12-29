"""Lectura y escritura genérica de patrones_persona (único dueño de la tabla)."""
from __future__ import annotations

from datetime import date, timezone
from typing import Any, Iterable
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.patron_persona import PatronPersona
from app.utils.fecha import ahora_argentina


def guardar(
    db: Session,
    usuario_id: UUID,
    tema: str,
    clave: str,
    datos: dict[str, Any],
    casos: int,
    hasta_fecha: date | None,
    commit: bool = True,
) -> PatronPersona:
    """Crea o pisa la fila de ese usuario, tema y clave."""
    ahora = ahora_argentina().astimezone(timezone.utc)
    fila = db.execute(
        select(PatronPersona).where(
            PatronPersona.usuario_id == usuario_id,
            PatronPersona.tema == tema,
            PatronPersona.clave == clave,
        )
    ).scalar_one_or_none()

    if fila is None:
        fila = PatronPersona(
            usuario_id=usuario_id,
            tema=tema,
            clave=clave,
            datos=datos,
            casos=casos,
            hasta_fecha=hasta_fecha,
            actualizado_en=ahora,
        )
        db.add(fila)
    else:
        fila.datos = datos
        fila.casos = casos
        fila.hasta_fecha = hasta_fecha
        fila.actualizado_en = ahora

    if commit:
        db.commit()
        db.refresh(fila)
    else:
        db.flush()
    return fila


def leer(
    db: Session,
    usuario_id: UUID,
    tema: str,
) -> dict[str, PatronPersona]:
    """Devuelve las filas guardadas de ese usuario y tema, indexadas por clave."""
    filas = (
        db.execute(
            select(PatronPersona).where(
                PatronPersona.usuario_id == usuario_id,
                PatronPersona.tema == tema,
            )
        )
        .scalars()
        .all()
    )
    return {fila.clave: fila for fila in filas}


def olvidar(
    db: Session,
    usuario_id: UUID,
    tema: str,
    menos: Iterable[str],
    commit: bool = True,
) -> int:
    """Borra las claves de ese tema que no están en `menos`."""
    conservar = set(menos)
    stmt = delete(PatronPersona).where(
        PatronPersona.usuario_id == usuario_id,
        PatronPersona.tema == tema,
    )
    if conservar:
        stmt = stmt.where(~PatronPersona.clave.in_(conservar))
    resultado = db.execute(stmt)
    if commit:
        db.commit()
    else:
        db.flush()
    return int(resultado.rowcount or 0)
