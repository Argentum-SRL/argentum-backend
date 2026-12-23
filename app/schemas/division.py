"""
Esquemas de la API de división de gastos (7.14 D0: calculadora rápida, sin guardar).
"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Optional

from pydantic import BaseModel, Field

from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.models.usuario import Moneda

# Topes de tamaño; los demás controles y sus textos están en el servicio.
PERSONAS_MAXIMAS = 50
CONSUMOS_MAXIMOS = 100
EXTRAS_MAXIMOS = 10
# Numeric(14, 2).
MONTO_MAXIMO = Decimal("999999999999.99")
PESO_MAXIMO = Decimal("100")

Monto = Annotated[Decimal, Field(gt=0, le=MONTO_MAXIMO, decimal_places=2)]
MontoOCero = Annotated[Decimal, Field(ge=0, le=MONTO_MAXIMO, decimal_places=2)]
Nombre = Annotated[str, Field(max_length=120)]


class PersonaCuentaIn(BaseModel):
    """valor: ajuste (partes iguales), partes, porcentaje o monto, según el modo."""

    nombre: Nombre
    puso: MontoOCero = Decimal("0")
    peso: Decimal = Field(default=Decimal("1"), gt=0, le=PESO_MAXIMO, decimal_places=2)
    valor: Optional[Decimal] = Field(
        default=None, ge=-MONTO_MAXIMO, le=MONTO_MAXIMO, decimal_places=2
    )
    no_paga: bool = False


class ConsumoCuentaIn(BaseModel):
    """Sin consumen, es de todos."""

    monto: Monto
    consumen: list[Nombre] = Field(default_factory=list, max_length=PERSONAS_MAXIMAS)


class ExtraCuentaIn(BaseModel):
    """Propina, cubierto, envío u otro. Sin forma, la de costumbre."""

    tipo: TipoExtra
    monto: Monto
    forma: Optional[FormaExtra] = None


class CuentaDivisionIn(BaseModel):
    """total: todo lo que se pagó. cuenta: lo que dio la cuenta, sin propina ni extras."""

    moneda: Moneda = Moneda.ARS
    personas: list[PersonaCuentaIn] = Field(max_length=PERSONAS_MAXIMAS)
    modo: ModoReparto = ModoReparto.IGUALES
    total: Optional[Monto] = None
    cuenta: Optional[Monto] = None
    propina_porcentaje: Optional[Decimal] = Field(default=None, ge=0, le=100, decimal_places=2)
    consumos: list[ConsumoCuentaIn] = Field(default_factory=list, max_length=CONSUMOS_MAXIMOS)
    extras: list[ExtraCuentaIn] = Field(default_factory=list, max_length=EXTRAS_MAXIMOS)


class ParteCuentaRead(BaseModel):
    """saldo: positivo si tiene que recibir, negativo si tiene que pasar."""

    nombre: str
    parte: Decimal
    puso: Decimal
    saldo: Decimal


class PaseCuentaRead(BaseModel):
    de: str
    a: str
    monto: Decimal


class CuentaDivisionRead(BaseModel):
    moneda: Moneda
    total: Decimal
    propina: Decimal
    diferencia: Decimal
    partes: list[ParteCuentaRead]
    pases: list[PaseCuentaRead]
