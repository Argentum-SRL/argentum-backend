"""
Puerta única de acceso a grupos de división de gastos (7.14 D1).

Toda ruta con grupo_id pasa por grupo_para_ver o grupo_para_cambiar. En D1 entra solo el dueño;
si el grupo no existe, es de otro o se borró, la respuesta es idéntica (404 NO_EXISTE_GRUPO).
grupo_para_cambiar bloquea la fila del grupo con SELECT ... FOR UPDATE antes de leer nada más,
para que dos escrituras simultáneas vayan de a una.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import (
    GRUPO_ARCHIVADO,
    GRUPO_BORRADO,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.services.division import errores
from app.services.division.errores import ErrorDivision


def _participante_dueno(
    db: Session, grupo: GrupoDivision, usuario_id: UUID
) -> ParticipanteDivision:
    """Participante del dueño dentro del grupo."""
    persona = db.scalar(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo.id,
            ParticipanteDivision.usuario_id == usuario_id,
        )
    )
    if persona is None:
        raise ErrorDivision(errores.NO_EXISTE_GRUPO, 404)
    return persona


def grupo_para_ver(
    db: Session, usuario_id: UUID, grupo_id: UUID
) -> tuple[GrupoDivision, ParticipanteDivision]:
    """Devuelve el grupo y el participante del dueño si el usuario puede verlo."""
    grupo = db.scalar(
        select(GrupoDivision).where(
            GrupoDivision.id == grupo_id,
            GrupoDivision.dueno_id == usuario_id,
            GrupoDivision.estado != GRUPO_BORRADO,
        )
    )
    if grupo is None:
        raise ErrorDivision(errores.NO_EXISTE_GRUPO, 404)
    return grupo, _participante_dueno(db, grupo, usuario_id)


def grupo_para_cambiar(
    db: Session,
    usuario_id: UUID,
    grupo_id: UUID,
    archivado_ok: bool = False,
) -> tuple[GrupoDivision, ParticipanteDivision]:
    """Bloquea el grupo para escritura y controla que sea del dueño y esté activo."""
    grupo = db.scalar(
        select(GrupoDivision)
        .where(
            GrupoDivision.id == grupo_id,
            GrupoDivision.dueno_id == usuario_id,
            GrupoDivision.estado != GRUPO_BORRADO,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if grupo is None:
        raise ErrorDivision(errores.NO_EXISTE_GRUPO, 404)
    if grupo.estado == GRUPO_ARCHIVADO and not archivado_ok:
        raise ErrorDivision(errores.GRUPO_CERRADO, 409)
    return grupo, _participante_dueno(db, grupo, usuario_id)


def persona_del_grupo(db: Session, grupo_id: UUID, persona_id: UUID) -> ParticipanteDivision:
    """Busca una persona exigiendo que pertenezca al grupo."""
    persona = db.scalar(
        select(ParticipanteDivision).where(
            ParticipanteDivision.id == persona_id,
            ParticipanteDivision.grupo_id == grupo_id,
        )
    )
    if persona is None:
        raise ErrorDivision(errores.NO_EXISTE_PERSONA, 404)
    return persona


def gasto_del_grupo(db: Session, grupo_id: UUID, gasto_id: UUID) -> GastoDivision:
    """Busca un gasto exigiendo que pertenezca al grupo."""
    gasto = db.scalar(
        select(GastoDivision).where(
            GastoDivision.id == gasto_id,
            GastoDivision.grupo_id == grupo_id,
        )
    )
    if gasto is None:
        raise ErrorDivision(errores.NO_EXISTE_GASTO, 404)
    return gasto


def pase_del_grupo(db: Session, grupo_id: UUID, pase_id: UUID) -> PaseDivision:
    """Busca un pase exigiendo que pertenezca al grupo."""
    pase = db.scalar(
        select(PaseDivision).where(
            PaseDivision.id == pase_id,
            PaseDivision.grupo_id == grupo_id,
        )
    )
    if pase is None:
        raise ErrorDivision(errores.NO_EXISTE_PASE, 404)
    return pase
