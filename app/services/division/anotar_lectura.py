"""
Lectura de lo que cada persona anotó en sus cuentas por un gasto o un pase (7.14 D2).
"""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.division import (
    ANOTACION_ANOTADO,
    ANOTACION_NO_ANOTADO,
    ANOTACION_POR_DECIDIR,
    GASTO_FIRME,
    AnotacionDivision,
    GastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.models.transaccion import Transaccion
from app.services.division.anotar_reintegro import compras_anotadas, reintegro_de_compra
from app.services.division.calculo import CENTAVO, CERO


def _monto_anot(anot: AnotacionDivision, monto_p: Decimal) -> Decimal:
    dp = anot.datos_pago or {}
    if "monto" in dp:
        return Decimal(str(dp["monto"])).quantize(CENTAVO)
    return monto_p.quantize(CENTAVO)


def anotacion_gasto_dict(
    gasto: GastoDivision,
    pagadores: Sequence[Any],
    yo_id: UUID,
    anots: Optional[Sequence[AnotacionDivision]],
) -> Optional[dict[str, Any]]:
    """Resumen de mi_anotacion de un gasto incluyendo pagos por medio y sin_anotar."""
    anot0 = next((a for a in (anots or ()) if a.medio == 0), None)
    a = sum((Decimal(p.monto) for p in pagadores if p.participante_id == yo_id), CERO)
    x = (
        Decimal(gasto.ajuste_monto)
        if gasto.ajuste_monto is not None and gasto.ajuste_participante_id == yo_id
        else CERO
    )
    monto_p = (a + x).quantize(CENTAVO)
    return anotacion_dict(
        anot0,
        gasto.borrado_en is not None or gasto.estado != GASTO_FIRME,
        anots_gasto=anots,
        monto_p=monto_p,
    )


def anotacion_dict(
    anot: Optional[AnotacionDivision],
    borrado: bool,
    *,
    anots_gasto: Optional[Sequence[AnotacionDivision]] = None,
    monto_p: Decimal = CERO,
) -> Optional[dict[str, Any]]:
    """Resumen de mi_anotacion para las respuestas de lectura de gastos y pases."""
    if anot is None or borrado or anot.estado == ANOTACION_NO_ANOTADO:
        return None
    pagos: list[dict[str, Any]] = []
    sin_anotar = CERO.quantize(CENTAVO)
    if anots_gasto:
        for a in anots_gasto:
            if a.transaccion_id is not None:
                pagos.append({
                    "transaccion_id": a.transaccion_id,
                    "cuenta_id": a.cuenta_id,
                    "monto": _monto_anot(a, monto_p),
                })
        if anot.estado == ANOTACION_ANOTADO and monto_p > CERO and pagos:
            suma = sum((p["monto"] for p in pagos), CERO)
            sin_anotar = max(monto_p - suma, CERO).quantize(CENTAVO)
    return {
        "estado": anot.estado,
        "transaccion_id": anot.transaccion_id,
        "cuenta_id": anot.cuenta_id,
        "pagos": pagos,
        "sin_anotar": sin_anotar,
    }


def contar_por_decidir(
    db: Session, grupo_id: UUID, participante_id: UUID, usuario_id: Optional[UUID] = None
) -> int:
    """Cantidad de gastos vivos del grupo que esperan decisión de esa persona."""
    stmt = (
        select(func.count(AnotacionDivision.id))
        .join(GastoDivision, AnotacionDivision.gasto_id == GastoDivision.id)
        .where(
            AnotacionDivision.grupo_id == grupo_id,
            AnotacionDivision.participante_id == participante_id,
            AnotacionDivision.medio == 0,
            AnotacionDivision.estado == ANOTACION_POR_DECIDIR,
            AnotacionDivision.congelada.is_(False),
            GastoDivision.borrado_en.is_(None),
            GastoDivision.estado == GASTO_FIRME,
        )
    )
    if usuario_id is not None:
        stmt = stmt.where(AnotacionDivision.usuario_id == usuario_id)
    else:
        stmt = stmt.join(
            ParticipanteDivision, ParticipanteDivision.id == AnotacionDivision.participante_id
        ).where(AnotacionDivision.usuario_id == ParticipanteDivision.usuario_id)
    return int(db.scalar(stmt) or 0)


def _de_mas(db: Session, anot: AnotacionDivision) -> Decimal:
    """Lo que el reintegro pasa mi parte del gasto: quedó como ingreso."""
    ids = (anot.datos_pago or {}).get("reintegro_de_mas", [])
    fila = db.get(Transaccion, UUID(ids[0])) if ids else None
    return Decimal(str(fila.monto if fila is not None else CERO)).quantize(CENTAVO)


def reintegro_dict(
    db: Session, gasto: GastoDivision, partes: Sequence[ParteGastoDivision],
    nombres: dict[UUID, str], yo_id: UUID, anot: Optional[AnotacionDivision],
) -> Optional[dict[str, Any]]:
    """El reintegro del gasto: el repartido o, si no hay, el de alguna de mis compras."""
    if gasto.reintegro_monto is not None:
        quien = gasto.reintegro_participante_id
        return {
            "monto": gasto.reintegro_monto, "participante_id": quien, "nombre": nombres[quien],
            "repartido": True, "de_mas": CERO.quantize(CENTAVO),
            "partes": [
                {"participante_id": pt.participante_id, "monto": pt.reintegro} for pt in partes
            ],
        }
    if anot is None:
        return None
    propio = None
    for _a, compra in compras_anotadas(db, gasto.id, yo_id, usuario_id=anot.usuario_id):
        propio = reintegro_de_compra(db, compra)
        if propio is not None:
            break
    if propio is None:
        return None
    return {
        "monto": propio["monto"], "participante_id": yo_id, "nombre": nombres[yo_id],
        "repartido": False, "de_mas": _de_mas(db, anot), "partes": [],
    }


def anotaciones_por_gastos(
    db: Session,
    gasto_ids: Sequence[UUID],
    participante_id: UUID,
    usuario_id: Optional[UUID] = None,
) -> dict[UUID, list[AnotacionDivision]]:
    """Una sola consulta con todas las anotaciones (medios 0..4) por gasto en orden."""
    if not gasto_ids:
        return {}
    stmt = select(AnotacionDivision).where(
        AnotacionDivision.gasto_id.in_(gasto_ids),
        AnotacionDivision.participante_id == participante_id,
    )
    if usuario_id is not None:
        stmt = stmt.where(AnotacionDivision.usuario_id == usuario_id)
    else:
        stmt = stmt.join(
            ParticipanteDivision, ParticipanteDivision.id == AnotacionDivision.participante_id
        ).where(AnotacionDivision.usuario_id == ParticipanteDivision.usuario_id)
    salida: dict[UUID, list[AnotacionDivision]] = {}
    for a in db.scalars(stmt.order_by(AnotacionDivision.medio.asc())).all():
        if a.gasto_id is not None:
            salida.setdefault(a.gasto_id, []).append(a)
    return salida


def anotaciones_por_pases(
    db: Session,
    pase_ids: Sequence[UUID],
    participante_id: UUID,
    usuario_id: Optional[UUID] = None,
) -> dict[UUID, AnotacionDivision]:
    """Una sola consulta para traer las anotaciones del usuario sobre una lista de pases."""
    if not pase_ids:
        return {}
    stmt = select(AnotacionDivision).where(
        AnotacionDivision.pase_id.in_(pase_ids),
        AnotacionDivision.participante_id == participante_id,
    )
    if usuario_id is not None:
        stmt = stmt.where(AnotacionDivision.usuario_id == usuario_id)
    else:
        stmt = stmt.join(
            ParticipanteDivision, ParticipanteDivision.id == AnotacionDivision.participante_id
        ).where(AnotacionDivision.usuario_id == ParticipanteDivision.usuario_id)
    return {
        a.pase_id: a
        for a in db.scalars(stmt).all()
        if a.pase_id is not None
    }
