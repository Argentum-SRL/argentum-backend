"""
Búsqueda de un gasto parecido en el grupo al leer un ticket (7.14 D4).
Solo consulta; no modifica nada.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import GastoDivision
from app.models.usuario import Moneda
from app.services.division.calculo import CENTAVO
from app.services.division.textos import _armar
from app.utils.formato import formatear_monto


def gasto_parecido(
    db: Session,
    grupo_id: UUID,
    total: Decimal,
    moneda: Moneda | str,
    fecha: date,
) -> Optional[dict[str, Any]]:
    """
    Busca un gasto sin eliminar del grupo con igual total y moneda y fecha a un día o menos
    (el más nuevo). Si existe, devuelve sus datos y el aviso recortado a 90 caracteres.
    """
    moneda_enum = moneda if isinstance(moneda, Moneda) else Moneda(moneda)
    total_q = Decimal(total).quantize(CENTAVO)
    desde = fecha - timedelta(days=1)
    hasta = fecha + timedelta(days=1)

    gasto = db.scalar(
        select(GastoDivision)
        .where(
            GastoDivision.grupo_id == grupo_id,
            GastoDivision.borrado_en.is_(None),
            GastoDivision.total == total_q,
            GastoDivision.moneda == moneda_enum,
            GastoDivision.fecha >= desde,
            GastoDivision.fecha <= hasta,
        )
        .order_by(
            GastoDivision.fecha.desc(),
            GastoDivision.fecha_creacion.desc(),
            GastoDivision.id.desc(),
        )
        .limit(1)
    )
    if gasto is None:
        return None

    monto_txt = formatear_monto(gasto.total, gasto.moneda)
    texto = _armar(
        "Ya hay un gasto igual: {descripcion}, {monto}. Fijate que no sea el mismo.",
        {"monto": monto_txt},
        {"descripcion": gasto.descripcion},
    )
    return {
        "id": gasto.id,
        "descripcion": gasto.descripcion,
        "fecha": gasto.fecha,
        "total": Decimal(gasto.total).quantize(CENTAVO),
        "texto": texto,
    }
