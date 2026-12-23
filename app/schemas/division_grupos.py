"""
Esquemas de la API de grupos, gastos, pases e historial de división de gastos (7.14 D1).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.models.usuario import Moneda
from app.schemas.division import (
    CONSUMOS_MAXIMOS,
    EXTRAS_MAXIMOS,
    MONTO_MAXIMO,
    PERSONAS_MAXIMAS,
    PESO_MAXIMO,
    Monto,
    Nombre,
)

NombreGrupo = Annotated[str, Field(max_length=80)]
Descripcion = Annotated[str, Field(max_length=120)]
Peso = Annotated[Decimal, Field(gt=0, le=PESO_MAXIMO, decimal_places=2)]
ValorParte = Annotated[Decimal, Field(ge=-MONTO_MAXIMO, le=MONTO_MAXIMO, decimal_places=2)]
Version = Annotated[int, Field(ge=1)]


class _EntradaBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PersonaNuevaIn(_EntradaBase):
    nombre: Nombre
    peso: Peso = Decimal("1")


class GrupoCreateIn(_EntradaBase):
    nombre: NombreGrupo
    moneda: Moneda = Moneda.ARS
    mi_nombre: Optional[Nombre] = None
    personas: list[PersonaNuevaIn] = Field(default_factory=list, max_length=PERSONAS_MAXIMAS - 1)


class GrupoUpdateIn(_EntradaBase):
    version: Version
    nombre: Optional[NombreGrupo] = None
    moneda: Optional[Moneda] = None


class VersionIn(_EntradaBase):
    version: Version


class PersonaUpdateIn(_EntradaBase):
    version: Version
    nombre: Optional[Nombre] = None
    peso: Optional[Peso] = None


class PagadorGastoIn(_EntradaBase):
    participante_id: UUID
    monto: Optional[Monto] = None


class ParteGastoIn(_EntradaBase):
    participante_id: UUID
    peso: Optional[Peso] = None
    valor: Optional[ValorParte] = None
    no_paga: bool = False


class ConsumoPersonaIn(_EntradaBase):
    participante_id: UUID
    peso: Optional[Peso] = None


class ConsumoGastoIn(_EntradaBase):
    descripcion: Optional[Descripcion] = None
    monto: Monto
    consumen: list[ConsumoPersonaIn] = Field(default_factory=list, max_length=PERSONAS_MAXIMAS)


class ExtraGastoIn(_EntradaBase):
    tipo: TipoExtra
    monto: Monto
    forma: Optional[FormaExtra] = None
    descripcion: Optional[Descripcion] = None


class GastoCreateIn(_EntradaBase):
    descripcion: Descripcion
    categoria: Optional[str] = Field(default=None, max_length=100)
    subcategoria: Optional[str] = Field(default=None, max_length=100)
    fecha: Optional[date] = None
    moneda: Optional[Moneda] = None
    total: Monto
    modo: ModoReparto = ModoReparto.IGUALES
    pagadores: list[PagadorGastoIn] = Field(default_factory=list, max_length=PERSONAS_MAXIMAS)
    partes: list[ParteGastoIn] = Field(default_factory=list, max_length=PERSONAS_MAXIMAS)
    consumos: list[ConsumoGastoIn] = Field(default_factory=list, max_length=CONSUMOS_MAXIMOS)
    extras: list[ExtraGastoIn] = Field(default_factory=list, max_length=EXTRAS_MAXIMOS)

    @model_validator(mode="after")
    def _consumos_solo_en_items(self) -> GastoCreateIn:
        if self.consumos and self.modo != ModoReparto.ITEMS:
            raise ValueError("Los consumos solo aplican al modo por consumo.")
        return self


class GastoUpdateIn(GastoCreateIn):
    version: Version


class PaseCreateIn(_EntradaBase):
    de_id: UUID
    a_id: UUID
    monto: Monto
    moneda: Optional[Moneda] = None
    fecha: Optional[date] = None


# ---- Salidas ----


class MiSaldoRead(BaseModel):
    moneda: Moneda
    saldo: Decimal


class GrupoListaRead(BaseModel):
    id: UUID
    nombre: str
    moneda: Moneda
    estado: str
    personas: int
    mis_saldos: list[MiSaldoRead]
    ultimo_cambio: datetime


class PersonaGrupoRead(BaseModel):
    id: UUID
    nombre: str
    peso: Decimal
    rol: str
    activo: bool


class SaldoPersonaRead(BaseModel):
    participante_id: UUID
    nombre: str
    saldo: Decimal


class PasePendienteRead(BaseModel):
    de_id: UUID
    de: str
    a_id: UUID
    a: str
    monto: Decimal


class MonedaGrupoRead(BaseModel):
    moneda: Moneda
    gastado: Decimal
    saldos: list[SaldoPersonaRead]
    pases: list[PasePendienteRead]


class GrupoDetalleRead(BaseModel):
    id: UUID
    nombre: str
    moneda: Moneda
    estado: str
    version: int
    mi_participante_id: UUID
    personas: list[PersonaGrupoRead]
    monedas: list[MonedaGrupoRead]


class PagadorGastoRead(BaseModel):
    participante_id: UUID
    nombre: str
    monto: Decimal


class GastoListaItemRead(BaseModel):
    id: UUID
    descripcion: str
    categoria: Optional[str]
    subcategoria: Optional[str]
    fecha: date
    moneda: Moneda
    total: Decimal
    modo: str
    estado: str
    version: int
    pagadores: list[PagadorGastoRead]
    mi_parte: Decimal
    eliminado_en: Optional[datetime]
    eliminado_por: Optional[str]


class GastosListaRead(BaseModel):
    total: int
    gastos: list[GastoListaItemRead]


class ParteGastoRead(BaseModel):
    participante_id: UUID
    nombre: str
    peso: Decimal
    valor: Optional[Decimal]
    no_paga: bool
    monto: Decimal


class ConsumoItemRead(BaseModel):
    participante_id: UUID
    nombre: str
    peso: Decimal


class ItemGastoRead(BaseModel):
    id: UUID
    orden: int
    tipo: str
    descripcion: Optional[str]
    monto: Decimal
    forma: str
    consumen: list[ConsumoItemRead]


class EventoDivisionRead(BaseModel):
    id: UUID
    fecha: datetime
    quien: Optional[str]
    tipo: str
    entidad: str
    entidad_id: Optional[UUID]
    texto: str
    antes: Optional[dict[str, Any]]
    despues: Optional[dict[str, Any]]


class GastoDetalleRead(GastoListaItemRead):
    turno: int
    cargado_por: str
    diferencia: Decimal
    partes: list[ParteGastoRead]
    items: list[ItemGastoRead]
    historial: list[EventoDivisionRead]


class PaseRead(BaseModel):
    id: UUID
    de_id: UUID
    de: str
    a_id: UUID
    a: str
    monto: Decimal
    moneda: Moneda
    fecha: date
    estado: str
    eliminado_en: Optional[datetime]
    eliminado_por: Optional[str]


class HistorialRead(BaseModel):
    total: int
    eventos: list[EventoDivisionRead]
