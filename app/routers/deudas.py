# -*- coding: utf-8 -*-
"""
Deudas (7.1 T0). Solo lectura; las altas llegan en T1 y T2.

GET /deudas/resumen: lo que la persona debe y le deben, con los pagos que vienen (resumen
único de app.services.deudas).
GET /deudas/cuota-estimada: cuánto sería la cuota de un préstamo en pesos con lo recibido y
la cantidad de cuotas, con la tasa promedio del BCRA (marcado como estimado). La persona
nunca carga una tasa (P2).
"""
from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.deuda import TipoDeuda
from app.models.usuario import Usuario
from app.schemas.deudas import CuotaEstimadaRead, ResumenDeudasRead
from app.services.deudas import resumen_deudas
from app.services.deudas.calculo import CANTIDAD_CUOTAS_MAXIMA, plan_prestamo
from app.services.deudas.tasas import tasa_estimada
from app.utils.fecha import hoy_argentina

router = APIRouter(prefix="/deudas", tags=["deudas"])


@router.get("/resumen", response_model=ResumenDeudasRead)
def ver_resumen(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Resumen de las deudas activas de la persona, calculado hoy."""
    return resumen_deudas(db, usuario.id, hoy_argentina())


@router.get("/cuota-estimada", response_model=CuotaEstimadaRead)
def ver_cuota_estimada(
    monto: Decimal = Query(..., gt=0, le=Decimal("999999999999")),
    cuotas: int = Query(..., ge=1, le=CANTIDAD_CUOTAS_MAXIMA),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cuota estimada de un préstamo en pesos; sin dato del BCRA, hay_dato es False."""
    tna = tasa_estimada(db, TipoDeuda.PRESTAMO, hoy_argentina())
    if tna is None:
        return CuotaEstimadaRead(hay_dato=False)
    plan = plan_prestamo(monto, cuotas, tna)
    total = sum((c.total for c in plan), Decimal("0.00"))
    return CuotaEstimadaRead(
        hay_dato=True,
        cuota=plan[0].total,
        total=total,
        costo_total=sum((c.costo for c in plan), Decimal("0.00")),
        tna=tna,
        es_estimado=True,
    )
