"""
Esquemas propios para invitados sin cuenta en división de gastos (7.14 D3 parte 3).

Ningún esquema de salida hereda de los esquemas con cuenta (division_grupos.py): nunca expone
mi_anotacion, tiene_anotado, mi_anotar, por_decidir, mis_avisos, transaccion_id, cuenta_id ni
usuario_id. Todas las entradas tienen extra="forbid" (422) y excluyen los campos propios de
cuentas de Argentum (mi_pago, mis_pagos, resto_sin_anotar, anotar, cuenta_id, transaccion_id,
parte_de_transaccion, familiar).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Optional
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

DescripcionInvitado = Annotated[str, Field(max_length=120)]
PesoInvitado = Annotated[Decimal, Field(gt=0, le=PESO_MAXIMO, decimal_places=2)]
ValorParteInvitado = Annotated[
    Decimal, Field(ge=-MONTO_MAXIMO, le=MONTO_MAXIMO, decimal_places=2)
]
VersionInvitado = Annotated[int, Field(ge=1)]


class _EntradaInvitadoBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- Entradas: link, entrar y pasar a cuenta ----


class VerLinkInvitadoIn(_EntradaInvitadoBase):
    token: str = Field(min_length=1, max_length=200)


class EntrarInvitadoIn(_EntradaInvitadoBase):
    token: str = Field(min_length=1, max_length=200)
    turnstile_token: str = Field(min_length=1, max_length=2048)
    participante_id: Optional[UUID] = None
    nombre: Optional[Nombre] = None


class PasarAMiCuentaIn(_EntradaInvitadoBase):
    anotar: Optional[Literal["siempre", "preguntar", "nunca"]] = None


# ---- Entradas: personas y perfil propio ----


class PersonaNuevaInvitadoIn(_EntradaInvitadoBase):
    nombre: Nombre
    peso: PesoInvitado = Decimal("1")


class YoUpdateInvitadoIn(_EntradaInvitadoBase):
    nombre: Optional[Nombre] = None
    alias_cobro: Optional[str] = Field(default=None, max_length=60)


# ---- Entradas: gastos, estados y reintegro repartido ----


class VersionInvitadoIn(_EntradaInvitadoBase):
    version: VersionInvitado


class PagadorGastoInvitadoIn(_EntradaInvitadoBase):
    participante_id: UUID
    monto: Optional[Monto] = None


class ParteGastoInvitadoIn(_EntradaInvitadoBase):
    participante_id: UUID
    peso: Optional[PesoInvitado] = None
    valor: Optional[ValorParteInvitado] = None
    no_paga: bool = False


class ConsumoPersonaInvitadoIn(_EntradaInvitadoBase):
    participante_id: UUID
    peso: Optional[PesoInvitado] = None


class ConsumoGastoInvitadoIn(_EntradaInvitadoBase):
    descripcion: Optional[DescripcionInvitado] = None
    monto: Monto
    consumen: list[ConsumoPersonaInvitadoIn] = Field(
        default_factory=list, max_length=PERSONAS_MAXIMAS
    )
    unidades: Optional[int] = Field(default=None, ge=1, le=999)


class ExtraGastoInvitadoIn(_EntradaInvitadoBase):
    tipo: TipoExtra
    monto: Monto
    forma: Optional[FormaExtra] = None
    descripcion: Optional[DescripcionInvitado] = None


class AjusteGastoInvitadoIn(_EntradaInvitadoBase):
    tipo: Literal["descuento", "recargo"]
    monto: Monto
    compartir: bool = False
    participante_id: Optional[UUID] = None


class GastoCreateInvitadoIn(_EntradaInvitadoBase):
    descripcion: DescripcionInvitado
    categoria: Optional[str] = Field(default=None, max_length=100)
    subcategoria: Optional[str] = Field(default=None, max_length=100)
    fecha: Optional[date] = None
    moneda: Optional[Moneda] = None
    total: Monto
    modo: ModoReparto = ModoReparto.IGUALES
    pagadores: list[PagadorGastoInvitadoIn] = Field(
        default_factory=list, max_length=PERSONAS_MAXIMAS
    )
    partes: list[ParteGastoInvitadoIn] = Field(
        default_factory=list, max_length=PERSONAS_MAXIMAS
    )
    consumos: list[ConsumoGastoInvitadoIn] = Field(
        default_factory=list, max_length=CONSUMOS_MAXIMOS
    )
    extras: list[ExtraGastoInvitadoIn] = Field(
        default_factory=list, max_length=EXTRAS_MAXIMOS
    )
    sin_marcar: list[UUID] = Field(default_factory=list, max_length=PERSONAS_MAXIMAS)
    ajuste: Optional[AjusteGastoInvitadoIn] = None

    @model_validator(mode="after")
    def _consumos_solo_en_items(self) -> GastoCreateInvitadoIn:
        if self.consumos and self.modo != ModoReparto.ITEMS:
            raise ValueError("Los consumos solo aplican al modo por consumo.")
        if self.sin_marcar and self.modo != ModoReparto.ITEMS:
            raise ValueError("Lo que nadie marcó solo aplica al modo por consumo.")
        return self


class GastoUpdateInvitadoIn(GastoCreateInvitadoIn):
    version: VersionInvitado


class MarcaConsumoInvitadoIn(_EntradaInvitadoBase):
    item_id: UUID
    cantidad: Optional[PesoInvitado] = None


class MisConsumosInvitadoIn(_EntradaInvitadoBase):
    marcas: list[MarcaConsumoInvitadoIn] = Field(
        default_factory=list, max_length=CONSUMOS_MAXIMOS
    )

    @model_validator(mode="after")
    def _sin_repetidos(self) -> MisConsumosInvitadoIn:
        ids = [m.item_id for m in self.marcas]
        if len(ids) != len(set(ids)):
            raise ValueError("Elegí cada consumo una sola vez.")
        return self


class GastoCalcularInvitadoIn(GastoCreateInvitadoIn):
    descripcion: Optional[DescripcionInvitado] = None
    gasto_id: Optional[UUID] = None


class ObjetarGastoInvitadoIn(_EntradaInvitadoBase):
    version: VersionInvitado
    motivo: Optional[str] = Field(default=None, max_length=200)


class ResolverGastoInvitadoIn(_EntradaInvitadoBase):
    version: VersionInvitado
    como: Literal["queda", "eliminar"]


class ReintegroInvitadoIn(_EntradaInvitadoBase):
    version: VersionInvitado
    monto: Monto
    repartir: bool = False
    fecha: Optional[date] = None
    participante_id: Optional[UUID] = None


# ---- Entradas: pases y perdones ----


class PaseCreateInvitadoIn(_EntradaInvitadoBase):
    de_id: UUID
    a_id: UUID
    monto: Monto
    moneda: Optional[Moneda] = None
    fecha: Optional[date] = None


class ConfirmarPaseInvitadoIn(_EntradaInvitadoBase):
    """Cuerpo vacío opcional para confirmar un pase como invitado (sin campos de cuentas)."""


class PerdonCreateInvitadoIn(_EntradaInvitadoBase):
    de_id: UUID
    a_id: UUID
    monto: Optional[Monto] = None
    moneda: Optional[Moneda] = None
    fecha: Optional[date] = None


# ---- Salidas (100% independientes de division_grupos.py) ----


class PersonaLibreInvitadoRead(BaseModel):
    id: UUID
    nombre: str


class VerLinkInvitadoRead(BaseModel):
    nombre_grupo: str
    rol: str
    personas_libres: list[PersonaLibreInvitadoRead]


class NovedadesInvitadoRead(BaseModel):
    ultimo_cambio: datetime
    version: int


class PersonaGrupoInvitadoRead(BaseModel):
    id: UUID
    nombre: str
    peso: Decimal
    rol: str
    activo: bool
    alias_cobro: Optional[str] = None
    con_acceso: bool = False


class SaldoPersonaInvitadoRead(BaseModel):
    participante_id: UUID
    nombre: str
    saldo: Decimal


class PasePendienteInvitadoRead(BaseModel):
    de_id: UUID
    de: str
    a_id: UUID
    a: str
    monto: Decimal


class MonedaGrupoInvitadoRead(BaseModel):
    moneda: Moneda
    gastado: Decimal
    saldos: list[SaldoPersonaInvitadoRead]
    pases: list[PasePendienteInvitadoRead]


class GrupoDetalleInvitadoRead(BaseModel):
    id: UUID
    nombre: str
    moneda: Moneda
    estado: str
    version: int
    mi_participante_id: Optional[UUID] = None
    mi_rol: str
    aprueba_dueno: bool
    editan: str
    resuelven: str
    por_aprobar: int
    en_duda: int
    ultimo_cambio: datetime
    mi_alias_cobro: Optional[str] = None
    personas: list[PersonaGrupoInvitadoRead]
    monedas: list[MonedaGrupoInvitadoRead]


class PagadorGastoInvitadoRead(BaseModel):
    participante_id: UUID
    nombre: str
    monto: Decimal


class DudaGastoInvitadoRead(BaseModel):
    participante_id: UUID
    nombre: str
    motivo: Optional[str]


class GastoListaItemInvitadoRead(BaseModel):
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
    cargado_por_id: UUID
    cargado_por: str
    puedo_editar: bool = False
    duda: Optional[DudaGastoInvitadoRead] = None
    pagadores: list[PagadorGastoInvitadoRead]
    mi_parte: Optional[Decimal] = None
    eliminado_en: Optional[datetime]
    eliminado_por: Optional[str]


class GastosListaInvitadoRead(BaseModel):
    total: int
    gastos: list[GastoListaItemInvitadoRead]


class ParteGastoInvitadoRead(BaseModel):
    participante_id: UUID
    nombre: str
    peso: Decimal
    valor: Optional[Decimal]
    no_paga: bool
    monto: Decimal
    sin_marcar: bool = False


class ConsumoItemInvitadoRead(BaseModel):
    participante_id: UUID
    nombre: str
    peso: Decimal


class ItemGastoInvitadoRead(BaseModel):
    id: UUID
    orden: int
    tipo: str
    descripcion: Optional[str]
    monto: Decimal
    forma: str
    unidades: Optional[int] = None
    consumen: list[ConsumoItemInvitadoRead]


class SinMarcarInvitadoRead(BaseModel):
    renglones: int
    monto: Decimal
    entre: list[UUID]
    texto: str


class EventoInvitadoRead(BaseModel):
    id: UUID
    fecha: datetime
    quien: Optional[str]
    tipo: str
    entidad: str
    entidad_id: Optional[UUID]
    texto: str
    antes: Optional[dict[str, Any]]
    despues: Optional[dict[str, Any]]


class ParteReintegroInvitadoRead(BaseModel):
    participante_id: UUID
    monto: Decimal


class ReintegroInvitadoRead(BaseModel):
    monto: Decimal
    participante_id: UUID
    nombre: str
    repartido: bool
    partes: list[ParteReintegroInvitadoRead]


class ParteAjusteInvitadoRead(BaseModel):
    participante_id: UUID
    monto: Decimal


class AjusteGastoInvitadoRead(BaseModel):
    tipo: Literal["descuento", "recargo"]
    monto: Decimal
    compartido: bool
    participante_id: UUID
    nombre: str
    partes: list[ParteAjusteInvitadoRead]


class GastoDetalleInvitadoRead(GastoListaItemInvitadoRead):
    turno: int
    diferencia: Decimal
    sin_marcar: Optional[SinMarcarInvitadoRead] = None
    partes: list[ParteGastoInvitadoRead]
    reintegro: Optional[ReintegroInvitadoRead] = None
    ajuste: Optional[AjusteGastoInvitadoRead] = None
    items: list[ItemGastoInvitadoRead]
    historial: list[EventoInvitadoRead]


class ParteCalculadaInvitadoRead(BaseModel):
    participante_id: UUID
    nombre: str
    monto: Decimal
    ajuste: Decimal
    queda: Decimal


class GastoCalculadoInvitadoRead(BaseModel):
    total: Decimal
    moneda: Moneda
    diferencia: Decimal
    partes: list[ParteCalculadaInvitadoRead]
    sin_marcar: Optional[SinMarcarInvitadoRead] = None


class PaseInvitadoRead(BaseModel):
    id: UUID
    de_id: UUID
    de: str
    a_id: UUID
    a: str
    monto: Decimal
    moneda: Moneda
    fecha: date
    estado: str
    tipo: str = "pase"
    cargado_por_id: UUID
    cargado_por: str
    puedo_editar: bool = False
    puedo_confirmar: bool = False
    eliminado_en: Optional[datetime]
    eliminado_por: Optional[str]


class HistorialInvitadoRead(BaseModel):
    total: int
    eventos: list[EventoInvitadoRead]
