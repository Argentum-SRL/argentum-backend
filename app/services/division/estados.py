"""
Estados de gastos en grupos compartidos (7.14 D3): "esto no fue así" (objetar y resolver) y
aprobación del dueño (aprobar).

Todas las funciones hacen flush y nunca commit; la sincronización con las cuentas de cada
participante corre desde acciones.py.
"""
from __future__ import annotations

from typing import Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.division import (
    GASTO_EN_DUDA,
    GASTO_FIRME,
    RESUELVEN_PARTES,
    ROL_DUENO,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
)
from app.services.division import aprobacion, errores
from app.services.division.acceso import gasto_del_grupo
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.services.division.gastos import eliminar_gasto


def objetar_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
    motivo: Optional[str] = None,
) -> GastoDivision:
    """Marca un gasto firme como en_duda con quién lo objetó y motivo opcional."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.GASTO_ELIMINADO, 409)
    if gasto.estado == GASTO_EN_DUDA:
        raise ErrorDivision(errores.YA_EN_DUDA, 409)
    if gasto.estado != GASTO_FIRME:
        raise ErrorDivision(errores.GASTO_NO_CUENTA, 409)
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)

    motivo_limpio = " ".join((motivo or "").split()) or None
    gasto.estado = GASTO_EN_DUDA
    gasto.duda_por_id = yo.id
    gasto.duda_motivo = motivo_limpio
    aprobacion.al_objetar(yo, gasto)
    gasto.version += 1
    db.flush()
    anotar(
        db,
        grupo,
        yo,
        "gasto_en_duda",
        "gasto",
        gasto.id,
        despues={"descripcion": gasto.descripcion, "motivo": motivo_limpio},
    )
    return gasto


def resolver_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
    como: str,
) -> GastoDivision:
    """Resuelve un gasto en_duda: 'queda' (dueño o quien objetó) o 'eliminar' (solo dueño)."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.GASTO_ELIMINADO, 409)
    if gasto.estado != GASTO_EN_DUDA:
        raise ErrorDivision(errores.NO_ESTA_EN_DUDA, 409)
    if yo.rol != ROL_DUENO:
        es_creador = grupo.resuelven == RESUELVEN_PARTES and gasto.cargado_por_id == yo.id
        if not es_creador:
            if gasto.duda_por_id != yo.id:
                raise ErrorDivision(errores.RESUELVE_DUENO, 403)
            if como == "eliminar":
                raise ErrorDivision(errores.SOLO_DUENO, 403)
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)

    gasto.duda_por_id = None
    gasto.duda_motivo = None
    if como == "eliminar":
        gasto.estado = GASTO_FIRME
        return eliminar_gasto(db, grupo, yo, gasto.id, version)

    aprobacion.al_resolver_queda(grupo, yo, gasto)
    gasto.version += 1
    db.flush()
    anotar(
        db,
        grupo,
        yo,
        "gasto_resuelto",
        "gasto",
        gasto.id,
        despues={"descripcion": gasto.descripcion},
    )
    return gasto


def aprobar_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
) -> tuple[GastoDivision, bool]:
    """Aprueba un gasto pendiente (solo dueño). Si ya estaba firme, no hace nada."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.GASTO_ELIMINADO, 409)
    if gasto.estado == GASTO_EN_DUDA:
        raise ErrorDivision(errores.GASTO_NO_CUENTA, 409)
    if gasto.estado == GASTO_FIRME:
        return gasto, False
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)

    aprobacion.al_aprobar(gasto)
    gasto.version += 1
    db.flush()
    anotar(
        db,
        grupo,
        yo,
        "gasto_aprobado",
        "gasto",
        gasto.id,
        despues={"descripcion": gasto.descripcion},
    )
    return gasto, True
