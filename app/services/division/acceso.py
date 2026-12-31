"""
Puerta única de acceso a grupos de división de gastos (7.14 D1-D3).

Toda ruta con grupo_id pasa por grupo_para_ver o grupo_para_cambiar. Entra cualquier participante
activo con cuenta de Argentum; si el grupo no existe, es ajeno, se borró o la persona está
inactiva, la respuesta es idéntica (404 NO_EXISTE_GRUPO). grupo_para_cambiar bloquea la fila del
grupo con SELECT ... FOR UPDATE antes de leer nada más, y controla en orden: acceso (404),
permiso (403) y archivado (409).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.division import (
    EDITAN_PROPIOS,
    GRUPO_ACTIVO,
    GRUPO_ARCHIVADO,
    GRUPO_BORRADO,
    ROL_CARGA,
    ROL_DUENO,
    ROL_MIRA,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
    SesionInvitadoDivision,
)
from app.services.bloqueo_tarjeta_service import bloquear_tarjetas_del_grupo
from app.services.division import errores
from app.services.division.errores import ErrorDivision

PERMISO_DUENO = "dueno"
PERMISO_CARGAR = "cargar"
PERMISO_LO_MIO = "lo_mio"


def _participante_activo(
    db: Session, grupo_id: UUID, usuario_id: UUID
) -> ParticipanteDivision:
    """Participante activo con esa cuenta dentro del grupo; si no, 404 NO_EXISTE_GRUPO."""
    persona = db.scalar(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo_id,
            ParticipanteDivision.usuario_id == usuario_id,
            ParticipanteDivision.activo.is_(True),
        )
    )
    if persona is None:
        raise ErrorDivision(errores.NO_EXISTE_GRUPO, 404)
    return persona


def controlar_permiso(yo: ParticipanteDivision, permiso: str) -> None:
    """Controla el rol del participante para el permiso pedido (403 si no le alcanza)."""
    if permiso == PERMISO_LO_MIO:
        return
    if permiso == PERMISO_CARGAR:
        if yo.rol not in (ROL_DUENO, ROL_CARGA):
            raise ErrorDivision(errores.SOLO_MIRA, 403)
        return
    if yo.rol != ROL_DUENO:
        raise ErrorDivision(errores.SOLO_DUENO, 403)


def puede_editar_item(
    grupo: GrupoDivision,
    yo: Optional[ParticipanteDivision],
    cargado_por_id: UUID,
    *,
    rol: Optional[str] = None,
) -> bool:
    """True si `yo` puede editar ese gasto o pase según rol, estado del grupo y opción editan."""
    if yo is None:
        return False
    rol_ef = rol if rol is not None else yo.rol
    if grupo.estado != GRUPO_ACTIVO or rol_ef not in (ROL_DUENO, ROL_CARGA):
        return False
    if grupo.editan == EDITAN_PROPIOS and rol_ef != ROL_DUENO:
        return cargado_por_id == yo.id
    return True


def controlar_edicion_item(
    grupo: GrupoDivision, yo: ParticipanteDivision, cargado_por_id: UUID
) -> None:
    """Frena con 403 EDITA_QUIEN_CARGO si editan='propios' y no cargó el item ni es dueño."""
    if grupo.editan == EDITAN_PROPIOS and yo.rol != ROL_DUENO and cargado_por_id != yo.id:
        raise ErrorDivision(errores.EDITA_QUIEN_CARGO, 403)


def grupo_para_ver(
    db: Session, usuario_id: UUID, grupo_id: UUID
) -> tuple[GrupoDivision, ParticipanteDivision]:
    """Devuelve el grupo y el participante activo si el usuario puede verlo."""
    grupo = db.scalar(
        select(GrupoDivision).where(
            GrupoDivision.id == grupo_id,
            GrupoDivision.estado != GRUPO_BORRADO,
        )
    )
    if grupo is None:
        raise ErrorDivision(errores.NO_EXISTE_GRUPO, 404)
    return grupo, _participante_activo(db, grupo.id, usuario_id)


def grupo_para_cambiar(
    db: Session,
    usuario_id: UUID,
    grupo_id: UUID,
    archivado_ok: bool = False,
    permiso: str = PERMISO_DUENO,
) -> tuple[GrupoDivision, ParticipanteDivision]:
    """Bloquea el grupo para escritura y controla acceso (404), permiso (403) y archivado (409)."""
    soy_activo = (
        select(ParticipanteDivision.id)
        .where(
            ParticipanteDivision.grupo_id == GrupoDivision.id,
            ParticipanteDivision.usuario_id == usuario_id,
            ParticipanteDivision.activo.is_(True),
        )
        .exists()
    )
    grupo = db.scalar(
        select(GrupoDivision)
        .where(
            GrupoDivision.id == grupo_id,
            GrupoDivision.estado != GRUPO_BORRADO,
            soy_activo,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if grupo is None:
        raise ErrorDivision(errores.NO_EXISTE_GRUPO, 404)
    bloquear_tarjetas_del_grupo(db, grupo.id)
    yo = _participante_activo(db, grupo.id, usuario_id)
    controlar_permiso(yo, permiso)
    if grupo.estado == GRUPO_ARCHIVADO and not archivado_ok:
        raise ErrorDivision(errores.GRUPO_CERRADO, 409)
    return grupo, yo


def tiene_sesion_viva(db: Session, persona: ParticipanteDivision) -> bool:
    """True si la persona tiene al menos una sesión de invitado abierta y sin vencer."""
    ahora = datetime.now(timezone.utc)
    return (
        db.scalar(
            select(SesionInvitadoDivision.id)
            .where(
                SesionInvitadoDivision.grupo_id == persona.grupo_id,
                SesionInvitadoDivision.participante_id == persona.id,
                SesionInvitadoDivision.cerrada_en.is_(None),
                SesionInvitadoDivision.vence_en > ahora,
            )
            .limit(1)
        )
        is not None
    )


def tiene_acceso(db: Session, persona: ParticipanteDivision) -> bool:
    """True si la persona está activa y tiene cuenta de Argentum o una sesión de invitado viva."""
    if not persona.activo:
        return False
    if persona.usuario_id is not None:
        return True
    return tiene_sesion_viva(db, persona)


def puede_confirmar(db: Session, persona: ParticipanteDivision) -> bool:
    """True si la persona tiene acceso al grupo y rol distinto de mirar."""
    return persona.rol != ROL_MIRA and tiene_acceso(db, persona)


def personas_con_acceso(db: Session, grupo_id: UUID) -> set[UUID]:
    """IDs de los participantes del grupo que tienen acceso, en una sola consulta."""
    ahora = datetime.now(timezone.utc)
    con_sesion = (
        select(SesionInvitadoDivision.id)
        .where(
            SesionInvitadoDivision.grupo_id == grupo_id,
            SesionInvitadoDivision.participante_id == ParticipanteDivision.id,
            SesionInvitadoDivision.cerrada_en.is_(None),
            SesionInvitadoDivision.vence_en > ahora,
        )
        .exists()
    )
    return set(
        db.scalars(
            select(ParticipanteDivision.id).where(
                ParticipanteDivision.grupo_id == grupo_id,
                ParticipanteDivision.activo.is_(True),
                or_(ParticipanteDivision.usuario_id.is_not(None), con_sesion),
            )
        ).all()
    )


def controlar_en_nombre_de(
    db: Session, quien: ParticipanteDivision, persona: ParticipanteDivision
) -> None:
    """Frena con 403 EN_NOMBRE_DE_OTRO si se actúa por otra persona que tiene acceso al grupo."""
    if persona.id != quien.id and tiene_acceso(db, persona):
        raise ErrorDivision(errores.EN_NOMBRE_DE_OTRO, 403)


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
