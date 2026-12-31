"""
Puerta única de acceso para invitados sin cuenta en división de gastos (7.14 D3 parte 3).

El token de sesión viaja solo en cookie HttpOnly por grupo ("arg_grupo_<grupo_id.hex>",
path "/division/invitado") y en la base se guarda únicamente su HMAC-SHA256 con clave_hmac()
sobre "division-sesion:" + token. Toda falla de sesión responde exactamente el mismo 404
LINK_NO_SIRVE sin revelar qué falló.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.claves import clave_hmac
from app.core.config import settings
from app.models.division import (
    GRUPO_ARCHIVADO,
    GRUPO_BORRADO,
    ROL_CARGA,
    ROL_MIRA,
    GrupoDivision,
    ParticipanteDivision,
    SesionInvitadoDivision,
)
from app.services.bloqueo_tarjeta_service import bloquear_tarjetas_del_grupo
from app.services.division import errores
from app.services.division.acceso import PERMISO_CARGAR, PERMISO_LO_MIO
from app.services.division.errores import ErrorDivision

PREFIJO_HMAC_SESION = "division-sesion:"
PREFIJO_COOKIE_GRUPO = "arg_grupo_"
PATH_COOKIE_INVITADO = "/division/invitado"
DURACION_SESION_DIAS = 90
MAX_AGE_COOKIE_INVITADO = DURACION_SESION_DIAS * 24 * 60 * 60
PERMISO_CON_PARTICIPANTE = "con_participante"


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def nombre_cookie_grupo(grupo_id: UUID) -> str:
    """Nombre de la cookie de sesión de invitado para un grupo."""
    return f"{PREFIJO_COOKIE_GRUPO}{grupo_id.hex}"


def cookie_secure(settings_override: Any = None) -> bool:
    """Misma condición Secure que app/core/auth.py (True solo en producción)."""
    s = settings_override or settings
    return getattr(s, "ENVIRONMENT", "development") == "production"


def hash_token_sesion(token: str) -> str:
    """HMAC-SHA256 en 64 hex del token de sesión con la clave HMAC vigente."""
    return hmac.new(
        clave_hmac(), (PREFIJO_HMAC_SESION + token).encode("utf-8"), hashlib.sha256
    ).hexdigest()


def leer_cookie_grupo(request: Any, grupo_id: UUID) -> Optional[str]:
    """Obtiene el token de la cookie de ese grupo, o None si no vino."""
    cookies = getattr(request, "cookies", None) or {}
    val = cookies.get(nombre_cookie_grupo(grupo_id))
    return val if isinstance(val, str) and val else None


def rol_efectivo(
    sesion: SesionInvitadoDivision, yo: Optional[ParticipanteDivision]
) -> str:
    """El más cerrado entre el rol de la sesión y el del participante (nunca dueño)."""
    if sesion.rol == ROL_MIRA or yo is None or yo.rol == ROL_MIRA:
        return ROL_MIRA
    return ROL_CARGA


def _participante_sesion_valido(
    db: Session,
    sesion: SesionInvitadoDivision,
    grupo_id: UUID,
    *,
    populate_existing: bool = False,
) -> tuple[bool, Optional[ParticipanteDivision]]:
    """Valida que si la sesión tiene participante, esté activo, del grupo y sin cuenta."""
    if sesion.participante_id is None:
        return True, None
    stmt = select(ParticipanteDivision).where(
        ParticipanteDivision.id == sesion.participante_id,
        ParticipanteDivision.grupo_id == grupo_id,
    )
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    yo = db.scalar(stmt)
    if yo is None or not yo.activo or yo.usuario_id is not None:
        return False, None
    return True, yo


def buscar_sesion_valida(
    db: Session, grupo_id: UUID, token: Optional[str]
) -> Optional[tuple[SesionInvitadoDivision, GrupoDivision, Optional[ParticipanteDivision]]]:
    """Devuelve (sesion, grupo, yo) si el token es válido para ese grupo, o None."""
    if not token:
        return None
    digest = hash_token_sesion(token)
    fila = db.execute(
        select(SesionInvitadoDivision, GrupoDivision)
        .join(GrupoDivision, GrupoDivision.id == SesionInvitadoDivision.grupo_id)
        .where(SesionInvitadoDivision.token_hmac == digest)
    ).first()
    if fila is None:
        return None
    sesion, grupo = fila
    ahora = datetime.now(timezone.utc)
    if (
        sesion.grupo_id != grupo_id
        or sesion.cerrada_en is not None
        or _utc(sesion.vence_en) <= ahora
        or grupo.estado == GRUPO_BORRADO
    ):
        return None
    ok, yo = _participante_sesion_valido(db, sesion, grupo.id)
    if not ok:
        return None
    return sesion, grupo, yo


def sesion_para_ver(
    db: Session, request: Any, grupo_id: UUID
) -> tuple[SesionInvitadoDivision, GrupoDivision, Optional[ParticipanteDivision]]:
    """Única puerta de lectura para invitados. Cualquier falla responde 404 LINK_NO_SIRVE."""
    token = leer_cookie_grupo(request, grupo_id)
    encontrada = buscar_sesion_valida(db, grupo_id, token)
    if encontrada is None:
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    return encontrada


def sesion_para_cambiar(
    db: Session,
    request: Any,
    grupo_id: UUID,
    *,
    archivado_ok: bool = False,
    permiso: str = PERMISO_CARGAR,
) -> tuple[SesionInvitadoDivision, GrupoDivision, Optional[ParticipanteDivision]]:
    """
    Puerta única de escritura para invitados: bloquea el grupo con FOR UPDATE y controla
    en orden sesión válida (404 LINK_NO_SIRVE), permiso (403) y archivado (409).
    """
    token = leer_cookie_grupo(request, grupo_id)
    if not token:
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    digest = hash_token_sesion(token)
    sesion = db.scalar(
        select(SesionInvitadoDivision).where(SesionInvitadoDivision.token_hmac == digest)
    )
    ahora = datetime.now(timezone.utc)
    if (
        sesion is None
        or sesion.grupo_id != grupo_id
        or sesion.cerrada_en is not None
        or _utc(sesion.vence_en) <= ahora
    ):
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)

    grupo = db.scalar(
        select(GrupoDivision)
        .where(GrupoDivision.id == grupo_id, GrupoDivision.estado != GRUPO_BORRADO)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if grupo is None:
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    bloquear_tarjetas_del_grupo(db, grupo.id)

    # Con el grupo bloqueado se re-lee la sesión y el participante: pudieron cerrarse o liberarse.
    db.refresh(sesion)
    if sesion.cerrada_en is not None or _utc(sesion.vence_en) <= datetime.now(timezone.utc):
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)

    ok, yo = _participante_sesion_valido(db, sesion, grupo.id, populate_existing=True)
    if not ok:
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)

    rol_ef = rol_efectivo(sesion, yo)
    if permiso == PERMISO_CARGAR:
        if yo is None or rol_ef != ROL_CARGA:
            raise ErrorDivision(errores.SOLO_MIRA, 403)
    elif permiso == PERMISO_CON_PARTICIPANTE:
        if yo is None:
            raise ErrorDivision(errores.SOLO_MIRA, 403)
    elif permiso != PERMISO_LO_MIO:
        raise ErrorDivision(errores.SOLO_DUENO, 403)

    if grupo.estado == GRUPO_ARCHIVADO and not archivado_ok:
        raise ErrorDivision(errores.GRUPO_CERRADO, 409)
    return sesion, grupo, yo
