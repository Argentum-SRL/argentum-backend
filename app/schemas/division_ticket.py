"""
Esquemas de la API de lectura y conversión de tickets en división de gastos (7.14 D4).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.division import FormaExtra, TipoExtra
from app.schemas.division import CONSUMOS_MAXIMOS, EXTRAS_MAXIMOS, Monto


class ConsumoTicketRead(BaseModel):
    descripcion: str
    monto: Optional[Decimal] = None
    monto_sugerido: Optional[Decimal] = None
    unidades: Optional[int] = None
    precio_unitario: Optional[Decimal] = None
    revisar: Optional[Literal["no_se_lee", "no_cierra", "no_figura"]] = None


class ExtraTicketRead(BaseModel):
    tipo: TipoExtra
    monto: Decimal
    forma: FormaExtra
    descripcion: Optional[str] = None


class DescuentoTicketRead(BaseModel):
    descripcion: str
    monto: Decimal


class AjusteTicketRead(BaseModel):
    tipo: Literal["descuento", "recargo"]
    monto: Decimal
    compartir: bool


class AvisoTicketRead(BaseModel):
    codigo: str
    texto: str


class ParecidoTicketRead(BaseModel):
    id: UUID
    descripcion: str
    fecha: date
    total: Decimal
    texto: str


class TicketBorradorRead(BaseModel):
    documento: str
    descripcion: str
    categoria: Optional[str] = None
    fecha: Optional[date] = None
    moneda: Optional[Literal["ARS", "USD"]] = None
    moneda_leida: Optional[str] = None
    total: Optional[Decimal] = None
    total_pagado: Optional[Decimal] = None
    total_sugerido: Optional[Decimal] = None
    modo: Literal["iguales", "items"]
    consumos: list[ConsumoTicketRead]
    extras: list[ExtraTicketRead]
    descuentos: list[DescuentoTicketRead]
    ajuste: Optional[AjusteTicketRead] = None
    propina_sugerida: Optional[Decimal] = None
    medio_pago: Optional[str] = None
    suma: Decimal
    diferencia: Optional[Decimal] = None
    cierra: bool
    avisos: list[AvisoTicketRead]
    parecido: Optional[ParecidoTicketRead] = None


class ConvertirTicketIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: Monto
    total_pagado: Monto
    pagado: Monto
    consumos: list[Monto] = Field(default_factory=list, max_length=CONSUMOS_MAXIMOS)
    extras: list[Monto] = Field(default_factory=list, max_length=EXTRAS_MAXIMOS)


class TicketConvertidoRead(BaseModel):
    total: Decimal
    consumos: list[Decimal]
    extras: list[Decimal]
    ajuste: Decimal
