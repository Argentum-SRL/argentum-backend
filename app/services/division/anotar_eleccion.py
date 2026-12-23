"""
Elección personal de si anotar en mis cuentas por grupo y por gasto (7.14 D2, E2).

- Por gasto (elegir_anotacion_gasto): es personal, no cambia versión ni deja evento.
- Por grupo (cambiar_preferencia_grupo): 'siempre', 'preguntar' o 'nunca'. Pasar a 'nunca' con
  algo anotado pide anotado='sacar'; volver desde 'nunca' resincroniza lo vivo en orden cronológico.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import (
    ANOTAR_NUNCA,
    GASTO_FIRME,
    PASE_RECHAZADO,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.services.division import errores
from app.services.division.acceso import gasto_del_grupo
from app.services.division.anotar_borrado import sacar_lo_anotado, tiene_anotado
from app.services.division.anotar_gastos import SIN_CAMBIO, sincronizar_gasto
from app.services.division.anotar_pases import sincronizar_pase
from app.services.division.errores import ErrorDivision


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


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

    gastos = list(
        db.scalars(
            select(GastoDivision).where(
                GastoDivision.grupo_id == grupo.id,
                GastoDivision.borrado_en.is_(None),
                GastoDivision.estado == GASTO_FIRME,
            )
        ).all()
    )
    pases = list(
        db.scalars(
            select(PaseDivision).where(
                PaseDivision.grupo_id == grupo.id,
                PaseDivision.borrado_en.is_(None),
                PaseDivision.estado != PASE_RECHAZADO,
            )
        ).all()
    )
    items: list[tuple[tuple, str, Any]] = [
        ((g.fecha, _utc(g.fecha_creacion), 0, str(g.id)), "gasto", g) for g in gastos
    ]
    items.extend(
        ((ps.fecha, _utc(ps.fecha_creacion), 1, str(ps.id)), "pase", ps) for ps in pases
    )
    items.sort(key=lambda par: par[0])

    for _clave, clase, obj in items:
        if clase == "gasto":
            sincronizar_gasto(
                db,
                grupo,
                obj,
                mi_pago=SIN_CAMBIO,
                usuario_pago_id=yo.usuario_id,
                al_restaurar=True,
                solo_usuario_id=yo.usuario_id,
            )
        else:
            sincronizar_pase(
                db,
                grupo,
                obj,
                usuario_pago_id=yo.usuario_id,
                conservar_datos=True,
                al_restaurar=True,
                solo_usuario_id=yo.usuario_id,
            )
