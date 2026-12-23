"""
Lectura de pases y perdones de un grupo de división (7.14 D1-D3).

Mudado desde lectura.py para mantener ambos módulos por debajo de 400 líneas.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.division import (
    PASE_AVISADO,
    PASE_RECHAZADO,
    ROL_MIRA,
    AnotacionDivision,
    EventoDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.services.division import anotar_lectura as al
from app.services.division.calculo import CENTAVO
from app.services.division.participantes import personas_del_grupo
from app.services.division.textos import texto_evento


def _q(valor: Decimal) -> Decimal:
    return Decimal(valor).quantize(CENTAVO)


def _nombres(db: Session, grupo_id: UUID) -> dict[UUID, str]:
    return {p.id: p.nombre for p in personas_del_grupo(db, grupo_id)}


def _pase_dict(
    pase: PaseDivision,
    nombres: dict[UUID, str],
    anot: AnotacionDivision | None = None,
    yo_id: UUID | None = None,
    *,
    puede_cargar: bool = True,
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
            and puede_cargar
        ),
        "mi_anotacion": al.anotacion_dict(
            anot, pase.borrado_en is not None or pase.estado == PASE_RECHAZADO
        ),
        "eliminado_en": pase.borrado_en,
        "eliminado_por": nombres.get(pase.borrado_por_id) if pase.borrado_por_id else None,
    }


def _puede_cargar(yo: Optional[ParticipanteDivision], rol_efectivo: Optional[str]) -> bool:
    if yo is None:
        return False
    rol_ef = rol_efectivo if rol_efectivo is not None else yo.rol
    return rol_ef != ROL_MIRA


def detalle_pase(
    db: Session,
    grupo: GrupoDivision,
    pase: PaseDivision,
    yo: ParticipanteDivision | None = None,
    *,
    rol_efectivo: Optional[str] = None,
) -> dict[str, Any]:
    """Un pase con los nombres actuales de quienes participan."""
    nombres = _nombres(db, grupo.id)
    anot = (
        al.anotaciones_por_pases(db, [pase.id], yo.id, yo.usuario_id).get(pase.id)
        if yo is not None and yo.usuario_id is not None
        else None
    )
    return _pase_dict(
        pase, nombres, anot, yo.id if yo is not None else None,
        puede_cargar=_puede_cargar(yo, rol_efectivo),
    )


def listar_pases(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision | None = None,
    eliminados: bool = False,
    *,
    rol_efectivo: Optional[str] = None,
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
    anots = (
        al.anotaciones_por_pases(db, [p.id for p in pases], yo.id, yo.usuario_id)
        if yo is not None and yo.usuario_id is not None
        else {}
    )
    yo_id = yo.id if yo is not None else None
    pc = _puede_cargar(yo, rol_efectivo)
    return [_pase_dict(ps, nombres, anots.get(ps.id), yo_id, puede_cargar=pc) for ps in pases]


def novedades_grupo(db: Session, grupo: GrupoDivision) -> dict[str, Any]:
    """Devuelve {ultimo_cambio, version} con una sola consulta de una fila por índice."""
    ultimo = (
        db.scalar(
            select(EventoDivision.fecha_creacion)
            .where(EventoDivision.grupo_id == grupo.id)
            .order_by(EventoDivision.fecha_creacion.desc(), EventoDivision.id.desc())
            .limit(1)
        )
        or grupo.fecha_creacion
    )
    return {"ultimo_cambio": ultimo, "version": grupo.version}


def evento_dict(ev: EventoDivision, nombres: dict[UUID, str]) -> dict[str, Any]:
    """Serializa un evento del grupo con su texto armado al leer."""
    quien = nombres.get(ev.participante_id) if ev.participante_id else None
    return {
        "id": ev.id,
        "fecha": ev.fecha_creacion,
        "quien": quien,
        "tipo": ev.tipo,
        "entidad": ev.entidad,
        "entidad_id": ev.entidad_id,
        "texto": texto_evento(ev.tipo, quien, ev.antes, ev.despues),
        "antes": ev.antes,
        "despues": ev.despues,
    }


def listar_historial(
    db: Session, grupo: GrupoDivision, limite: int = 50, desde: int = 0
) -> dict[str, Any]:
    """Historial paginado del grupo, lo más nuevo primero."""
    total = int(
        db.scalar(select(func.count(EventoDivision.id)).where(EventoDivision.grupo_id == grupo.id))
        or 0
    )
    eventos = list(
        db.scalars(
            select(EventoDivision)
            .where(EventoDivision.grupo_id == grupo.id)
            .order_by(EventoDivision.fecha_creacion.desc(), EventoDivision.id.desc())
            .offset(desde)
            .limit(limite)
        ).all()
    )
    if not eventos:
        return {"total": total, "eventos": []}
    nombres = _nombres(db, grupo.id)
    return {"total": total, "eventos": [evento_dict(ev, nombres) for ev in eventos]}
