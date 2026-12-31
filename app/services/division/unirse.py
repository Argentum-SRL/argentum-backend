"""
Sumarse a un grupo de división de gastos con una cuenta de Argentum mediante link (7.14 D3 p2).

- ver_link: valida el link y muestra nombre del grupo, rol, si ya estoy y personas libres.
- unirse_por_link: toma una persona libre o crea una nueva, maneja reingresos, controla
  si lo sacó el dueño y resincroniza lo suyo en orden cronológico. Quien toma un nombre o
  vuelve conserva el rol que tenía: un link de cargar no saca un 'mira' puesto por el dueño.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.division import (
    ANOTAR_SIEMPRE,
    GRUPO_ARCHIVADO,
    GRUPO_BORRADO,
    ROL_CARGA,
    EventoDivision,
    GrupoDivision,
    ParticipanteDivision,
)
from app.models.usuario import Usuario
from app.services.bloqueo_tarjeta_service import bloquear_tarjetas_del_grupo
from app.services.division import avisos, errores
from app.services.division.acceso import (
    persona_del_grupo,
    personas_con_acceso,
    tiene_sesion_viva,
)
from app.services.division.anotar_resincronizar import resincronizar_persona
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar as anotar_evento
from app.services.division.invitaciones import invitacion_por_token
from app.services.division.participantes import (
    PERSONAS_MAXIMAS,
    _siguiente_fecha_persona,
    limpiar_nombre,
    personas_del_grupo,
)


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def _dec(valor: Decimal) -> str:
    return str(Decimal(valor).quantize(CENTAVO))


def ver_link(db: Session, usuario: Usuario, token: str) -> dict[str, Any]:
    """Vista previa de un link vigente: solo nombre del grupo, rol, ya_estoy y personas libres."""
    inv, grupo = invitacion_por_token(db, token)
    yo_activo = db.scalar(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo.id,
            ParticipanteDivision.usuario_id == usuario.id,
            ParticipanteDivision.activo.is_(True),
        )
    )
    ya_estoy = yo_activo is not None
    libres: list[dict[str, Any]] = []
    if inv.rol == ROL_CARGA:
        ocupados = personas_con_acceso(db, grupo.id)
        libres = [
            {"id": p.id, "nombre": p.nombre}
            for p in personas_del_grupo(db, grupo.id)
            if p.activo and not p.es_pozo and p.id not in ocupados
        ]
    return {
        "nombre_grupo": grupo.nombre,
        "rol": inv.rol,
        "ya_estoy": ya_estoy,
        "grupo_id": grupo.id if ya_estoy else None,
        "personas_libres": libres,
    }


def _me_saco_el_dueno(db: Session, grupo_id: UUID, persona_id: UUID) -> bool:
    """True si el último evento relevante de esa persona en el grupo fue persona_sacada."""
    ultimo = db.scalar(
        select(EventoDivision)
        .where(
            EventoDivision.grupo_id == grupo_id,
            EventoDivision.entidad == "persona",
            EventoDivision.entidad_id == persona_id,
            EventoDivision.tipo.in_(("persona_sacada", "persona_se_fue", "persona_vuelta")),
        )
        .order_by(EventoDivision.fecha_creacion.desc(), EventoDivision.id.desc())
        .limit(1)
    )
    return ultimo is not None and ultimo.tipo == "persona_sacada"


def unirse_por_link(
    db: Session,
    usuario: Usuario,
    token: str,
    *,
    participante_id: Optional[UUID] = None,
    nombre: Optional[str] = None,
    anotar: Optional[str] = None,
) -> tuple[GrupoDivision, ParticipanteDivision]:
    """Suma al usuario al grupo usando un link de carga vigente y resincroniza sus cuentas."""
    inv, grupo_ref = invitacion_por_token(db, token)
    grupo = db.scalar(
        select(GrupoDivision)
        .where(GrupoDivision.id == grupo_ref.id, GrupoDivision.estado != GRUPO_BORRADO)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # Con el grupo bloqueado se lee de nuevo el link: lo pueden haber apagado recién.
    db.refresh(inv)
    if (
        grupo is None
        or inv.revocada_en is not None
        or _utc(inv.vence_en) <= datetime.now(timezone.utc)
    ):
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    bloquear_tarjetas_del_grupo(db, grupo.id)

    yo_ext = db.scalar(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo.id,
            ParticipanteDivision.usuario_id == usuario.id,
        )
    )
    if yo_ext is not None and yo_ext.activo:
        return grupo, yo_ext

    if inv.rol != ROL_CARGA:
        raise ErrorDivision(errores.LINK_SOLO_MIRA, 403)
    if grupo.estado == GRUPO_ARCHIVADO:
        raise ErrorDivision(errores.GRUPO_CERRADO, 409)

    if yo_ext is not None:
        if _me_saco_el_dueno(db, grupo.id, yo_ext.id):
            raise ErrorDivision(errores.TE_SACARON, 403)
        personas = personas_del_grupo(db, grupo.id)
        if sum(1 for p in personas if p.activo) >= PERSONAS_MAXIMAS:
            raise ErrorDivision(errores.GRUPO_LLENO)
        yo_ext.activo = True
        if anotar is not None:
            yo_ext.anotar = anotar
        inv.usos += 1
        grupo.version += 1
        db.flush()
        ev = anotar_evento(
            db,
            grupo,
            yo_ext,
            "persona_vuelta",
            "persona",
            yo_ext.id,
            despues={"nombre": yo_ext.nombre, "peso": _dec(yo_ext.peso)},
        )
        resincronizar_persona(db, grupo, yo_ext)
        avisos.avisar(db, grupo, yo_ext, ev, {"por_link": True})
        return grupo, yo_ext

    if (participante_id is None) == (nombre is None):
        raise ErrorDivision(errores.ELEGI_NOMBRE, 400)

    anotar_final = anotar if anotar is not None else ANOTAR_SIEMPRE
    persona: ParticipanteDivision
    try:
        with db.begin_nested():
            if participante_id is not None:
                persona = persona_del_grupo(db, grupo.id, participante_id)
                if (
                    not persona.activo
                    or persona.es_pozo
                    or persona.usuario_id is not None
                ):
                    raise ErrorDivision(errores.NOMBRE_OCUPADO, 409)
                if tiene_sesion_viva(db, persona):
                    raise ErrorDivision(errores.NOMBRE_EN_USO, 409)
                persona.usuario_id = usuario.id
                persona.alias_cobro = None
                persona.anotar = anotar_final
            else:
                limpio, clave = limpiar_nombre(nombre or "")
                personas = personas_del_grupo(db, grupo.id)
                existente = next((p for p in personas if p.clave_persona == clave), None)
                if existente is not None and existente.activo:
                    raise ErrorDivision(errores.PERSONA_REPETIDA)
                if sum(1 for p in personas if p.activo) >= PERSONAS_MAXIMAS:
                    raise ErrorDivision(errores.GRUPO_LLENO)
                if existente is not None:
                    if existente.usuario_id is not None:
                        raise ErrorDivision(errores.NOMBRE_OCUPADO, 409)
                    if tiene_sesion_viva(db, existente):
                        raise ErrorDivision(errores.NOMBRE_EN_USO, 409)
                    existente.activo = True
                    existente.nombre = limpio
                    existente.usuario_id = usuario.id
                    existente.alias_cobro = None
                    existente.anotar = anotar_final
                    persona = existente
                else:
                    persona = ParticipanteDivision(
                        grupo_id=grupo.id,
                        usuario_id=usuario.id,
                        nombre=limpio,
                        clave_persona=clave,
                        peso=Decimal("1.00"),
                        rol=ROL_CARGA,
                        anotar=anotar_final,
                        activo=True,
                        fecha_creacion=_siguiente_fecha_persona(personas),
                    )
                    db.add(persona)
            db.flush()
    except IntegrityError:
        concurrente = db.scalar(
            select(ParticipanteDivision).where(
                ParticipanteDivision.grupo_id == grupo.id,
                ParticipanteDivision.usuario_id == usuario.id,
                ParticipanteDivision.activo.is_(True),
            )
        )
        if concurrente is not None:
            return grupo, concurrente
        raise

    inv.usos += 1
    grupo.version += 1
    db.flush()
    ev = anotar_evento(
        db,
        grupo,
        persona,
        "persona_entro",
        "persona",
        persona.id,
        despues={"nombre": persona.nombre, "peso": _dec(persona.peso)},
    )
    resincronizar_persona(db, grupo, persona)
    avisos.avisar(db, grupo, persona, ev)
    return grupo, persona
