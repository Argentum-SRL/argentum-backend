"""
Estructuras de datos de un ticket leído por foto o PDF (7.14 D4).
Solo dataclasses inmutables, sin lógica ni acceso a base de datos.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

TIPOS_RENGLON = (
    "consumo",
    "propina",
    "cubierto",
    "envio",
    "descuento",
    "impuesto",
    "recargo",
)


@dataclass(frozen=True)
class RenglonLeido:
    """Un renglón impreso en el ticket (artículo, extra, descuento o impuesto)."""

    descripcion: str
    cantidad: Optional[Decimal]
    precio_unitario: Optional[Decimal]
    importe: Optional[Decimal]
    tipo: str
    descuento_de: Optional[int] = None
    de_banco: bool = False


@dataclass(frozen=True)
class TicketLeido:
    """Lo que se leyó de una foto o PDF antes de armar las cuentas del borrador."""

    documento: str
    comercio: str
    categoria: Optional[str]
    fecha: Optional[date]
    moneda: Optional[str]
    moneda_escrita: Optional[str]
    total: Optional[Decimal]
    medio_pago: Optional[str]
    propina_sugerida: Optional[Decimal]
    renglones: tuple[RenglonLeido, ...]
    en_texto: Optional[frozenset[Decimal]] = None
