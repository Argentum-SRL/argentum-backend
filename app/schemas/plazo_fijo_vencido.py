# -*- coding: utf-8 -*-
"""Esquemas de la web para plazos fijos vencidos y avisos de cuentas (paso V6)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field


class PlazoFijoVencidoRead(BaseModel):
    """Un plazo fijo vencido con lo que hace falta para la pregunta de la web."""

    billetera_id: UUID
    nombre_visible: str
    billetera_nombre: str
    moneda: str
    fecha_vencimiento: date
    total: Decimal
    dias: int
    tna: Optional[Decimal] = None
    tna_hoy: Optional[Decimal] = None
    meta_id: Optional[UUID] = None
    meta_nombre: Optional[str] = None
    cuenta_destino: Optional[str] = None


class RenovarPlazoFijoBody(BaseModel):
    """Renovar: días (30 a 3.650) y tasa por año (0 a 1.000); sin dato, los de siempre."""

    dias: Optional[int] = Field(default=None)
    tna: Optional[Decimal] = Field(default=None)


class VolvioPlazoFijoBody(BaseModel):
    """Volvió a la cuenta: total si volvió más y, si es de una meta, si sigue para ella."""

    total: Optional[Decimal] = Field(default=None, gt=0)
    sigue_para_meta: Optional[bool] = None


class PlazoFijoResultado(BaseModel):
    """Cómo quedó: renovado (con su vencimiento) o la cuenta que recibió la plata."""

    accion: str
    billetera_id: UUID
    monto: Decimal
    fecha_vencimiento: Optional[date] = None
    tna: Optional[Decimal] = None
    destino_id: Optional[UUID] = None
    destino_nombre: Optional[str] = None


class AvisoCuentaRead(BaseModel):
    """Un aviso de una cuenta (16A) para su detalle."""

    billetera_id: UUID
    tipo: str
    texto: str
    monto: Decimal
    moneda: str
