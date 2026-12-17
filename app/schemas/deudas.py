"""Esquemas de la API de deudas (7.1 T0). Solo lectura por ahora."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from pydantic import BaseModel


class PagoPendienteRead(BaseModel):
    deuda_id: UUID
    nombre: str
    sentido: str
    tipo: str
    moneda: str
    numero_cuota: Optional[int] = None
    fecha: date
    monto: Decimal
    es_estimado: bool
    atrasado: bool
    dias_atraso: int


class DeudaResumenRead(BaseModel):
    id: UUID
    sentido: str
    tipo: str
    nombre: str
    moneda: str
    saldo: Decimal
    falta_pagar: Optional[Decimal] = None
    cantidad_cuotas: Optional[int] = None
    cuotas_pagas: int
    proximo: Optional[PagoPendienteRead] = None
    cuotas_atrasadas: int
    dias_atraso: int
    situacion_bcra: Optional[int] = None
    es_estimado: bool
    tna: Optional[Decimal] = None


class ResumenDeudasRead(BaseModel):
    hoy: date
    debes: list[DeudaResumenRead]
    te_deben: list[DeudaResumenRead]
    total_debes: dict[str, Decimal]
    total_te_deben: dict[str, Decimal]
    pagos_proximos: list[PagoPendienteRead]
    con_atraso: int


class CuotaEstimadaRead(BaseModel):
    """Cuota estimada de un préstamo en pesos con la tasa promedio del BCRA."""

    hay_dato: bool
    cuota: Optional[Decimal] = None
    total: Optional[Decimal] = None
    costo_total: Optional[Decimal] = None
    tna: Optional[Decimal] = None
    es_estimado: bool = True
