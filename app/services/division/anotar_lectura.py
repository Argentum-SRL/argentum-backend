"""
Lectura de lo que cada persona anotó en sus cuentas por un gasto o un pase (7.14 D2).
"""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import AnotacionDivision, GastoDivision, ParteGastoDivision
from app.models.transaccion import Transaccion
from app.services.division.anotar_reintegro import reintegro_de_compra
from app.services.division.calculo import CENTAVO, CERO


def anotacion_dict(anot: Optional[AnotacionDivision], borrado: bool) -> Optional[dict[str, Any]]:
    """Resumen de mi_anotacion para las respuestas de lectura de gastos y pases."""
    if anot is None or borrado:
        return None
    return {"estado": anot.estado, "transaccion_id": anot.transaccion_id, "cuenta_id": anot.cuenta_id}


def _de_mas(db: Session, anot: AnotacionDivision) -> Decimal:
    """Lo que el reintegro pasa mi parte del gasto: quedó como ingreso."""
    ids = (anot.datos_pago or {}).get("reintegro_de_mas", [])
    fila = db.get(Transaccion, UUID(ids[0])) if ids else None
    return Decimal(str(fila.monto if fila is not None else CERO)).quantize(CENTAVO)


def reintegro_dict(
    db: Session, gasto: GastoDivision, partes: Sequence[ParteGastoDivision],
    nombres: dict[UUID, str], yo_id: UUID, anot: Optional[AnotacionDivision],
) -> Optional[dict[str, Any]]:
    """El reintegro del gasto: el repartido o, si no hay, el de mi compra."""
    if gasto.reintegro_monto is not None:
        quien = gasto.reintegro_participante_id
        return {
            "monto": gasto.reintegro_monto, "participante_id": quien, "nombre": nombres[quien],
            "repartido": True, "de_mas": CERO.quantize(CENTAVO),
            "partes": [
                {"participante_id": pt.participante_id, "monto": pt.reintegro} for pt in partes
            ],
        }
    compra = db.get(Transaccion, anot.transaccion_id) if anot and anot.transaccion_id else None
    propio = reintegro_de_compra(db, compra) if compra is not None else None
    if propio is None:
        return None
    return {
        "monto": propio["monto"], "participante_id": yo_id, "nombre": nombres[yo_id],
        "repartido": False, "de_mas": _de_mas(db, anot), "partes": [],
    }


def anotaciones_por_gastos(
    db: Session, gasto_ids: Sequence[UUID], participante_id: UUID
) -> dict[UUID, AnotacionDivision]:
    """Una sola consulta para traer las anotaciones del usuario sobre una lista de gastos."""
    if not gasto_ids:
        return {}
    return {
        a.gasto_id: a
        for a in db.scalars(
            select(AnotacionDivision).where(
                AnotacionDivision.gasto_id.in_(gasto_ids),
                AnotacionDivision.participante_id == participante_id,
            )
        ).all()
        if a.gasto_id is not None
    }


def anotaciones_por_pases(
    db: Session, pase_ids: Sequence[UUID], participante_id: UUID
) -> dict[UUID, AnotacionDivision]:
    """Una sola consulta para traer las anotaciones del usuario sobre una lista de pases."""
    if not pase_ids:
        return {}
    return {
        a.pase_id: a
        for a in db.scalars(
            select(AnotacionDivision).where(
                AnotacionDivision.pase_id.in_(pase_ids),
                AnotacionDivision.participante_id == participante_id,
            )
        ).all()
        if a.pase_id is not None
    }
