"""
Links de invitación a un grupo de división de gastos (7.14 D3 parte 2).

El token se genera con secrets.token_urlsafe(32) y nunca se guarda ni se registra: en la base
queda solo su HMAC-SHA256 con clave_hmac() sobre "division-link:" + token. La URL usa fragmento
("#") para que el navegador nunca envíe el token al servidor.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.claves import clave_hmac
from app.core.config import settings
from app.models.division import (
    GRUPO_BORRADO,
    GrupoDivision,
    InvitacionDivision,
    ParticipanteDivision,
    SesionInvitadoDivision,
)
from app.services.division import errores
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar

MAX_LINKS_ACTIVOS = 10
PREFIJO_HMAC_LINK = "division-link:"


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def hash_token_link(token: str) -> str:
    """HMAC-SHA256 en 64 hex del token de link con la clave HMAC vigente."""
    return hmac.new(
        clave_hmac(), (PREFIJO_HMAC_LINK + token).encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _link_dict(inv: InvitacionDivision, ahora: datetime) -> dict[str, Any]:
    return {
        "id": inv.id,
        "rol": inv.rol,
        "vence_en": inv.vence_en,
        "usos": inv.usos,
        "fecha_creacion": inv.fecha_creacion,
        "activo": inv.revocada_en is None and _utc(inv.vence_en) > ahora,
    }


def crear_link(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    rol: str,
    dias: int = 7,
) -> dict[str, Any]:
    """Crea un link de invitación y devuelve la URL una sola vez. Frena si ya hay 10 activos."""
    ahora = datetime.now(timezone.utc)
    vencimientos = db.scalars(
        select(InvitacionDivision.vence_en).where(
            InvitacionDivision.grupo_id == grupo.id,
            InvitacionDivision.revocada_en.is_(None),
        )
    ).all()
    activos = sum(1 for v in vencimientos if _utc(v) > ahora)
    if activos >= MAX_LINKS_ACTIVOS:
        raise ErrorDivision(errores.DEMASIADOS_LINKS, 400)

    token = secrets.token_urlsafe(32)
    vence_en = ahora + timedelta(days=dias)
    inv = InvitacionDivision(
        grupo_id=grupo.id,
        token_hmac=hash_token_link(token),
        rol=rol,
        vence_en=vence_en,
        creada_por_id=yo.id,
    )
    db.add(inv)
    db.flush()
    anotar(
        db,
        grupo,
        yo,
        "link_creado",
        "invitacion",
        inv.id,
        despues={"rol": inv.rol, "vence_en": inv.vence_en.isoformat()},
    )
    base_url = settings.FRONTEND_URL.rstrip("/")
    return {
        "id": inv.id,
        "rol": inv.rol,
        "vence_en": inv.vence_en,
        "url": f"{base_url}/g#{token}",
    }


def listar_links(db: Session, grupo: GrupoDivision) -> list[dict[str, Any]]:
    """Lista todos los links del grupo sin token ni URL, lo más nuevo primero."""
    ahora = datetime.now(timezone.utc)
    links = db.scalars(
        select(InvitacionDivision)
        .where(InvitacionDivision.grupo_id == grupo.id)
        .order_by(InvitacionDivision.fecha_creacion.desc(), InvitacionDivision.id.desc())
    ).all()
    return [_link_dict(inv, ahora) for inv in links]


def apagar_link(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    link_id: UUID,
    *,
    cerrar_entradas: bool = True,
) -> dict[str, Any]:
    """Revoca un link y, con cerrar_entradas, cierra sesiones de invitado de ese link."""
    inv = db.scalar(
        select(InvitacionDivision).where(
            InvitacionDivision.id == link_id,
            InvitacionDivision.grupo_id == grupo.id,
        )
    )
    if inv is None:
        raise ErrorDivision(errores.NO_EXISTE_LINK, 404)

    ahora = datetime.now(timezone.utc)
    ya_apagado = inv.revocada_en is not None
    if not ya_apagado:
        inv.revocada_en = ahora
    if cerrar_entradas:
        db.execute(
            update(SesionInvitadoDivision)
            .where(
                SesionInvitadoDivision.invitacion_id == inv.id,
                SesionInvitadoDivision.cerrada_en.is_(None),
            )
            .values(cerrada_en=ahora),
            execution_options={"synchronize_session": False},
        )
    if not ya_apagado:
        db.flush()
        anotar(db, grupo, yo, "link_apagado", "invitacion", inv.id)
    elif cerrar_entradas:
        db.flush()
    return _link_dict(inv, ahora)


def invitacion_por_token(db: Session, token: str) -> tuple[InvitacionDivision, GrupoDivision]:
    """Busca un link vigente por HMAC; inexistente, vencido, apagado o grupo borrado → 404."""
    if not token:
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    digest = hash_token_link(token)
    fila = db.execute(
        select(InvitacionDivision, GrupoDivision)
        .join(GrupoDivision, GrupoDivision.id == InvitacionDivision.grupo_id)
        .where(InvitacionDivision.token_hmac == digest)
    ).first()
    if fila is None:
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    inv, grupo = fila
    ahora = datetime.now(timezone.utc)
    if (
        grupo.estado == GRUPO_BORRADO
        or inv.revocada_en is not None
        or _utc(inv.vence_en) <= ahora
    ):
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    return inv, grupo
