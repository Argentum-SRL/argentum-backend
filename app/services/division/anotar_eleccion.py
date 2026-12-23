"""
Elección personal de si anotar en mis cuentas por grupo y por gasto (7.14 D2, E2).

- Por gasto (elegir_anotacion_gasto): es personal, no cambia versión ni deja evento.
- Por grupo (cambiar_preferencia_grupo): 'siempre', 'preguntar' o 'nunca'. Pasar a 'nunca' con
  algo anotado pide anotado='sacar'; volver desde 'nunca' resincroniza lo vivo en orden cronológico.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.division import (
    ANOTAR_NUNCA,
    GASTO_FIRME,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
)
from app.services.division import errores
from app.services.division.acceso import gasto_del_grupo
from app.services.division.anotar_borrado import sacar_lo_anotado, tiene_anotado
from app.services.division.anotar_gastos import SIN_CAMBIO, sincronizar_gasto
from app.services.division.anotar_resincronizar import resincronizar_persona
from app.services.division.errores import ErrorDivision


def elegir_anotacion_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    anotar: bool,
    mi_pago: Any = None,
    mis_pagos: Any = None,
    resto_sin_anotar: bool = False,
) -> GastoDivision:
    """Decide si este gasto se anota en mis cuentas (y con qué pago o medios si corresponde)."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.GASTO_ELIMINADO, 409)
    if gasto.estado != GASTO_FIRME:
        raise ErrorDivision(errores.GASTO_NO_CUENTA, 409)
    if yo.anotar == ANOTAR_NUNCA:
        if anotar or mi_pago is not None or mis_pagos is not None:
            raise ErrorDivision(errores.GRUPO_SIN_ANOTAR, 400)
        return gasto
    sincronizar_gasto(
        db,
        grupo,
        gasto,
        mi_pago=mi_pago if mi_pago is not None else SIN_CAMBIO,
        mis_pagos=mis_pagos if mis_pagos is not None else SIN_CAMBIO,
        resto_sin_anotar=resto_sin_anotar,
        usuario_pago_id=yo.usuario_id,
        anotar=anotar,
        solo_usuario_id=yo.usuario_id,
    )
    return gasto


def cambiar_preferencia_grupo(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    nuevo: str,
    anotado: Optional[str] = None,
) -> None:
    """Cambia si el grupo se anota siempre, preguntando o nunca. No sube versión ni deja evento."""
    antes = yo.anotar
    if antes == nuevo:
        return

    if nuevo == ANOTAR_NUNCA:
        hay = tiene_anotado(db, grupo.id, yo.usuario_id)
        if hay and anotado != "sacar":
            raise ErrorDivision(errores.ANOTADO_FALTA, 409)
        sacar_lo_anotado(db, grupo.id, yo.usuario_id, conservar_anotaciones=True)
        yo.anotar = ANOTAR_NUNCA
        db.flush()
        return

    yo.anotar = nuevo
    db.flush()
    if antes != ANOTAR_NUNCA:
        return

    resincronizar_persona(db, grupo, yo)
