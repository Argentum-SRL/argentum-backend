"""
Esquemas de la API para compartir grupos de división (7.14 D3 parte 2):
links, sumarse con cuenta, salir, pasar el grupo, perfil propio y sumar a gastos anteriores.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.usuario import Moneda
from app.schemas.division import Nombre
from app.schemas.division_grupos import Version


class _EntradaBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- Links ----


class LinkCreateIn(_EntradaBase):
    rol: Literal["carga", "mira"]
    dias: Literal[1, 7, 30, 90] = 7


class LinkApagarIn(_EntradaBase):
    cerrar_entradas: bool = True


class LinkCreadoRead(BaseModel):
    id: UUID
    rol: str
    vence_en: datetime
    url: str


class LinkRead(BaseModel):
    id: UUID
    rol: str
    vence_en: datetime
    usos: int
    fecha_creacion: datetime
    activo: bool


# ---- Sumarse con cuenta ----


class VerLinkIn(_EntradaBase):
    token: str = Field(min_length=1, max_length=200)


class PersonaLibreRead(BaseModel):
    id: UUID
    nombre: str


class VerLinkRead(BaseModel):
    nombre_grupo: str
    rol: str
    ya_estoy: bool
    grupo_id: Optional[UUID] = None
    personas_libres: list[PersonaLibreRead]


class UnirseIn(_EntradaBase):
    token: str = Field(min_length=1, max_length=200)
    participante_id: Optional[UUID] = None
    nombre: Optional[Nombre] = None
    anotar: Optional[Literal["siempre", "preguntar", "nunca"]] = None


# ---- Salir, pasar el grupo y lo mío ----


class SalirGrupoIn(_EntradaBase):
    anotado: Optional[Literal["dejar", "sacar"]] = None


class PasarGrupoIn(_EntradaBase):
    persona_id: UUID
    version: Version


class YoUpdateIn(_EntradaBase):
    nombre: Optional[Nombre] = None
    alias_cobro: Optional[str] = Field(default=None, max_length=60)
    avisos: Optional[Literal["todos", "mios", "nunca"]] = None


# ---- Sumar a gastos anteriores ----


class GastoVersionIn(_EntradaBase):
    gasto_id: UUID
    version: Version


class SumarAGastosIn(_EntradaBase):
    gastos: list[GastoVersionIn] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _sin_repetidos(self) -> SumarAGastosIn:
        ids = [g.gasto_id for g in self.gastos]
        if len(ids) != len(set(ids)):
            raise ValueError("Elegí cada gasto una sola vez.")
        return self


class GastoAnteriorItemRead(BaseModel):
    id: UUID
    version: int
    descripcion: str
    fecha: date
    moneda: Moneda
    total: Decimal
    se_puede: bool
    motivo: Optional[str] = None


class GastosAnterioresRead(BaseModel):
    total: int
    gastos: list[GastoAnteriorItemRead]
