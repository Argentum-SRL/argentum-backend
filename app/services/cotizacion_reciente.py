# -*- coding: utf-8 -*-
"""
app/services/cotizacion_reciente.py — Dólar oficial reciente (hoy o últimos 7 días).
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models.cotizacion_dolar import CotizacionDolar
from app.utils.fecha import hoy_argentina

TEXTO_SIN_DOLAR = "No tengo el valor del dólar de hoy. Probá de nuevo en un rato."


class CotizacionNoDisponibleError(ValueError):
    """Se lanza cuando hace falta cotización oficial y no hay ninguna en los últimos 7 días."""


def cotizacion_oficial_reciente(
    db: Session | None,
    hoy: date | None = None,
) -> CotizacionDolar | None:
    """
    Devuelve la cotización oficial del día `hoy` o, si no hay, la más reciente dentro de
    los 7 días anteriores (`hoy - 7` inclusive). Si no hay ninguna, devuelve None.
    """
    if db is None:
        return None
    fecha_ref = hoy or hoy_argentina()
    desde = fecha_ref - timedelta(days=7)
    stmt = (
        select(CotizacionDolar)
        .where(
            CotizacionDolar.tipo == "oficial",
            CotizacionDolar.fecha >= desde,
            CotizacionDolar.fecha <= fecha_ref,
        )
        .order_by(desc(CotizacionDolar.fecha), desc(CotizacionDolar.fecha_registro))
    )
    return db.execute(stmt).scalars().first()
