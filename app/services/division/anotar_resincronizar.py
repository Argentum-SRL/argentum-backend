"""
Resincronización cronológica de las cuentas de un participante en un grupo (7.14 D2-D3).

Lo usan cambiar_preferencia_grupo (al salir de 'nunca'), unirse con cuenta y reactivar a una
persona con cuenta. Recorre gastos firmes y pases no rechazados del más viejo al más nuevo con
al_restaurar=True; lo congelado no se toca y lo pagado sin cuenta queda en falta_pago.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select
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
from app.services.division.anotar_gastos import SIN_CAMBIO, sincronizar_gasto
from app.services.division.anotar_pases import sincronizar_pase
from app.services.division.anotar_volver import (
    descongelar_al_volver,
    gasto_sin_cambios_al_volver,
    pase_sin_cambios_al_volver,
)


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def resincronizar_persona(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
) -> None:
    """Descongela al volver (si corresponde) y rehace lo cambiado en orden cronológico."""
    if yo.usuario_id is None or not yo.activo or yo.anotar == ANOTAR_NUNCA:
        return

    gastos_desc, pases_desc = descongelar_al_volver(db, grupo, yo)

    cond_gasto = (GastoDivision.borrado_en.is_(None)) & (GastoDivision.estado == GASTO_FIRME)
    if gastos_desc:
        cond_gasto = or_(cond_gasto, GastoDivision.id.in_(gastos_desc))
    gastos = list(
        db.scalars(
            select(GastoDivision).where(GastoDivision.grupo_id == grupo.id, cond_gasto)
        ).all()
    )

    cond_pase = (PaseDivision.borrado_en.is_(None)) & (PaseDivision.estado != PASE_RECHAZADO)
    if pases_desc:
        cond_pase = or_(cond_pase, PaseDivision.id.in_(pases_desc))
    pases = list(
        db.scalars(
            select(PaseDivision).where(PaseDivision.grupo_id == grupo.id, cond_pase)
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
            if obj.id in gastos_desc and gasto_sin_cambios_al_volver(
                db, grupo, yo, obj, gastos_desc[obj.id]
            ):
                continue
            sincronizar_gasto(
                db,
                grupo,
                obj,
                mi_pago=SIN_CAMBIO,
                usuario_pago_id=None,
                al_restaurar=True,
                solo_usuario_id=yo.usuario_id,
            )
        else:
            if obj.id in pases_desc and pase_sin_cambios_al_volver(
                db, grupo, yo, obj, pases_desc[obj.id]
            ):
                continue
            sincronizar_pase(
                db,
                grupo,
                obj,
                usuario_pago_id=None,
                conservar_datos=True,
                al_restaurar=True,
                solo_usuario_id=yo.usuario_id,
            )
