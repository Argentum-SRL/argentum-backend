"""
Tasa estimada de una deuda (7.1 T0). Solo lee la base: nunca llama afuera.

La persona nunca carga una tasa (P2). Para estimar el costo de un préstamo o de un adelanto
se usa la tasa de préstamos personales que publica el BCRA (promedio ponderado por monto de
lo otorgado cada día); para el descubierto, la de adelantos en cuenta corriente. Las guarda
el job diario de tasas (tasas_service._actualizar_tasas_credito).

Como el dato diario salta de un día a otro, se toma la mediana de los últimos 20 días con
dato dentro de los últimos 45 días (un mes hábil, robusta a un día raro). Sin dato, None:
quien la usa lo muestra como que falta el dato, nunca inventa una tasa.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.deuda import TipoDeuda
from app.models.tasa_entidad import TasaEntidad
from app.services.tasas_service import (
    CLAVE_ADELANTOS_CUENTA_CORRIENTE,
    CLAVE_PRESTAMOS_PERSONALES,
    FUENTE_CREDITO_BCRA,
)

DIAS_VENTANA = 45
CANTIDAD_DATOS = 20

# Qué serie del BCRA estima cada tipo de deuda. Una deuda con una persona no tiene interés.
_CLAVE_POR_TIPO = {
    TipoDeuda.PRESTAMO: CLAVE_PRESTAMOS_PERSONALES,
    TipoDeuda.ADELANTO_SUELDO: CLAVE_PRESTAMOS_PERSONALES,
    TipoDeuda.DESCUBIERTO: CLAVE_ADELANTOS_CUENTA_CORRIENTE,
}


def tasa_estimada(db: Session, tipo: TipoDeuda, hoy: date) -> Optional[Decimal]:
    """TNA estimada en % (4 decimales) para un tipo de deuda; 0 para personas; None sin dato."""
    if tipo == TipoDeuda.PERSONA:
        return Decimal("0")
    clave = _CLAVE_POR_TIPO.get(tipo)
    if clave is None:
        return None
    valores = db.execute(
        select(TasaEntidad.tna)
        .where(
            TasaEntidad.fuente == FUENTE_CREDITO_BCRA,
            TasaEntidad.clave == clave,
            TasaEntidad.fecha_dato <= hoy,
            TasaEntidad.fecha_dato >= hoy - timedelta(days=DIAS_VENTANA),
        )
        .order_by(TasaEntidad.fecha_dato.desc())
        .limit(CANTIDAD_DATOS)
    ).scalars().all()
    if not valores:
        return None
    return Decimal(str(median(Decimal(str(v)) for v in valores))).quantize(
        Decimal("0.0001"), rounding=ROUND_HALF_UP
    )
