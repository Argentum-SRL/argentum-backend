"""
Lectura de pases y perdones de un grupo de división (7.14 D1-D3).

Mudado desde lectura.py para mantener ambos módulos por debajo de 400 líneas.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import (
    PASE_AVISADO,
    PASE_RECHAZADO,
    AnotacionDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.services.division import anotar_lectura as al
from app.services.division.calculo import CENTAVO
from app.services.division.participantes import personas_del_grupo


def _q(valor: Decimal) -> Decimal:
    return Decimal(valor).quantize(CENTAVO)


def _nombres(db: Session, grupo_id: UUID) -> dict[UUID, str]:
    return {p.id: p.nombre for p in personas_del_grupo(db, grupo_id)}


def _pase_dict(
    pase: PaseDivision,
    nombres: dict[UUID, str],
    anot: AnotacionDivision | None = None,
    yo_id: UUID | None = None,
) -> dict[str, Any]:
    return {
        "id": pase.id,
        "de_id": pase.de_id,
        "de": nombres[pase.de_id],
        "a_id": pase.a_id,
        "a": nombres[pase.a_id],
        "monto": _q(pase.monto),
        "moneda": pase.moneda,
        "fecha": pase.fecha,
        "estado": pase.estado,
        "tipo": pase.tipo,
        "cargado_por_id": pase.cargado_por_id,
        "cargado_por": nombres[pase.cargado_por_id],
        "puedo_confirmar": (
            pase.estado == PASE_AVISADO
            and pase.borrado_en is None
            and yo_id is not None
            and pase.a_id == yo_id
        ),
        "mi_anotacion": al.anotacion_dict(
            anot, pase.borrado_en is not None or pase.estado == PASE_RECHAZADO
        ),
        "eliminado_en": pase.borrado_en,
        "eliminado_por": nombres.get(pase.borrado_por_id) if pase.borrado_por_id else None,
    }


def detalle_pase(
    db: Session, grupo: GrupoDivision, pase: PaseDivision, yo: ParticipanteDivision | None = None
) -> dict[str, Any]:
    """Un pase con los nombres actuales de quienes participan."""
    nombres = _nombres(db, grupo.id)
    anot = al.anotaciones_por_pases(db, [pase.id], yo.id).get(pase.id) if yo is not None else None
    return _pase_dict(pase, nombres, anot, yo.id if yo is not None else None)


def listar_pases(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision | None = None,
    eliminados: bool = False,
) -> list[dict[str, Any]]:
    """Lista de pases hechos en el grupo, lo más nuevo primero."""
    cond = [PaseDivision.grupo_id == grupo.id]
    if not eliminados:
        cond.append(PaseDivision.borrado_en.is_(None))
    pases = list(
        db.scalars(
            select(PaseDivision)
            .where(*cond)
            .order_by(
                PaseDivision.fecha.desc(), PaseDivision.fecha_creacion.desc(), PaseDivision.id.desc()
            )
        ).all()
    )
    if not pases:
        return []
    nombres = _nombres(db, grupo.id)
    anots = al.anotaciones_por_pases(db, [p.id for p in pases], yo.id) if yo is not None else {}
    yo_id = yo.id if yo is not None else None
    return [_pase_dict(ps, nombres, anots.get(ps.id), yo_id) for ps in pases]
