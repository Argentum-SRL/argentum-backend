"""
Esquemas de la API de grupos, gastos, pases e historial de división de gastos (7.14 D1).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.models.transaccion import MetodoPago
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
    aprueba_dueno: Optional[bool] = None
    editan: Optional[Literal["todos", "propios"]] = None
    resuelven: Optional[Literal["dueno", "partes"]] = None


class VersionIn(_EntradaBase):
    version: Version


class ObjetarGastoIn(_EntradaBase):
    version: Version
    motivo: Optional[str] = Field(default=None, max_length=200)


class ResolverGastoIn(_EntradaBase):
    version: Version
    como: Literal["queda", "eliminar"]


class PersonaUpdateIn(_EntradaBase):
    version: Version
    nombre: Optional[Nombre] = None
    peso: Optional[Peso] = None
    rol: Optional[Literal["carga", "mira"]] = None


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
    unidades: Optional[int] = Field(default=None, ge=1, le=999)


class ExtraGastoIn(_EntradaBase):
    tipo: TipoExtra
    monto: Monto
    forma: Optional[FormaExtra] = None
    descripcion: Optional[Descripcion] = None


class MiPagoIn(_EntradaBase):
    """Cómo pagué mi parte en un gasto: un movimiento ya cargado, o una cuenta/tarjeta."""

    transaccion_id: Optional[UUID] = None
    cuenta_id: Optional[UUID] = None
    metodo_pago: Optional[MetodoPago] = None
    tarjeta_id: Optional[UUID] = None
    cuotas: Optional[int] = Field(default=None, ge=1, le=120)

    @model_validator(mode="after")
    def _validar_forma(self) -> MiPagoIn:
        otros = (self.cuenta_id, self.metodo_pago, self.tarjeta_id, self.cuotas)
        if self.transaccion_id is not None:
            if any(v is not None for v in otros):
                raise ValueError("Elegí un movimiento ya cargado o una cuenta, no los dos.")
            return self
        if self.cuenta_id is None and self.tarjeta_id is None:
            raise ValueError("Elegí un movimiento ya cargado, una cuenta o una tarjeta.")
        if self.cuotas is not None and self.tarjeta_id is None:
            raise ValueError("Las cuotas aplican solo con tarjeta.")
        if self.metodo_pago == MetodoPago.CREDITO and self.tarjeta_id is None:
            raise ValueError("Para crédito elegí una tarjeta.")
        if (
            self.tarjeta_id is not None
            and self.metodo_pago is not None
            and self.metodo_pago != MetodoPago.CREDITO
        ):
            raise ValueError("Con tarjeta el medio de pago tiene que ser crédito.")
        return self


class MedioPagoIn(MiPagoIn):
    """Un medio de pago con el monto que puse por ese medio."""

    monto: Monto


class AjusteGastoIn(_EntradaBase):
    """Descuento o recargo de quien pagó el gasto."""

    tipo: Literal["descuento", "recargo"]
    monto: Monto
    compartir: bool = False
    participante_id: Optional[UUID] = None


def _validar_pagos_gasto(
    mi_pago: Optional[MiPagoIn],
    mis_pagos: Optional[list[MedioPagoIn]],
    anotar: Optional[bool],
) -> None:
    if mi_pago is not None and mis_pagos is not None:
        raise ValueError("Elegí un solo pago o varios medios, no los dos.")
    if (mi_pago is not None or mis_pagos is not None) and anotar is False:
        raise ValueError("Para elegir con qué pagaste, el gasto se tiene que anotar.")
    if mis_pagos is not None:
        txs = [m.transaccion_id for m in mis_pagos if m.transaccion_id is not None]
        if len(txs) != len(set(txs)):
            raise ValueError("Elegí cada movimiento una sola vez.")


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
    sin_marcar: list[UUID] = Field(default_factory=list, max_length=PERSONAS_MAXIMAS)
    mi_pago: Optional[MiPagoIn] = None
    mis_pagos: Optional[list[MedioPagoIn]] = Field(default=None, min_length=1, max_length=5)
    resto_sin_anotar: bool = False
    anotar: Optional[bool] = None
    ajuste: Optional[AjusteGastoIn] = None

    @model_validator(mode="after")
    def _consumos_solo_en_items(self) -> GastoCreateIn:
        if self.consumos and self.modo != ModoReparto.ITEMS:
            raise ValueError("Los consumos solo aplican al modo por consumo.")
        if self.sin_marcar and self.modo != ModoReparto.ITEMS:
            raise ValueError("Lo que nadie marcó solo aplica al modo por consumo.")
        _validar_pagos_gasto(self.mi_pago, self.mis_pagos, self.anotar)
        return self


class GastoUpdateIn(GastoCreateIn):
    version: Version


class MarcaConsumoIn(_EntradaBase):
    """Consumo que marcó la persona (con cantidad opcional si el consumo tiene unidades)."""

    item_id: UUID
    cantidad: Optional[Peso] = None


class MisConsumosIn(_EntradaBase):
    """Reemplaza todo lo marcado por quien opera en un gasto por consumo."""

    marcas: list[MarcaConsumoIn] = Field(default_factory=list, max_length=CONSUMOS_MAXIMOS)

    @model_validator(mode="after")
    def _sin_repetidos(self) -> MisConsumosIn:
        ids = [m.item_id for m in self.marcas]
        if len(ids) != len(set(ids)):
            raise ValueError("Elegí cada consumo una sola vez.")
        return self


class GastoCalcularIn(GastoCreateIn):
    """Vista previa del reparto de un gasto sin guardar nada (no exige descripción)."""

    descripcion: Optional[Descripcion] = None
    gasto_id: Optional[UUID] = None


class MiAnotacionGastoIn(_EntradaBase):
    """Elección personal sobre si anotar un gasto en mis cuentas."""

    anotar: bool
    mi_pago: Optional[MiPagoIn] = None
    mis_pagos: Optional[list[MedioPagoIn]] = Field(default=None, min_length=1, max_length=5)
    resto_sin_anotar: bool = False

    @model_validator(mode="after")
    def _pago_pide_anotar(self) -> MiAnotacionGastoIn:
        _validar_pagos_gasto(self.mi_pago, self.mis_pagos, self.anotar)
        return self


class MiAnotacionGrupoIn(_EntradaBase):
    """Preferencia de la persona para anotar los gastos del grupo."""

    anotar: Literal["siempre", "preguntar", "nunca"]
    anotado: Optional[Literal["sacar"]] = None


class PerdonCreateIn(_EntradaBase):
    """Perdonar toda o parte de una deuda dentro del grupo."""

    de_id: UUID
    a_id: UUID
    monto: Optional[Monto] = None
    moneda: Optional[Moneda] = None
    fecha: Optional[date] = None
    familiar: bool = False


class ReintegroIn(_EntradaBase):
    """
    Reintegro del banco: de quien pagó (repartir=false) o repartido entre todos. De una compra mía
    con tarjeta se puede decir a dónde volvió: al resumen (y a cuál, si ya se pagó) o a una cuenta.
    """

    version: Version
    monto: Optional[Monto] = None  # No hace falta si volvió en pesos (monto_pesos).
    repartir: bool = False
    fecha: Optional[date] = None
    participante_id: Optional[UUID] = None
    transaccion_id: Optional[UUID] = None
    destino: Optional[Literal["resumen", "cuenta"]] = None
    billetera_id: Optional[UUID] = None
    monto_pesos: Optional[Monto] = None
    resumen: Optional[Literal["pagado", "siguiente"]] = None

    @model_validator(mode="after")
    def _con_monto(self) -> ReintegroIn:
        if self.monto is None and self.monto_pesos is None:
            raise ValueError("Ingresá el monto del reintegro.")
        if self.destino != "cuenta" and (self.billetera_id or self.monto_pesos):
            raise ValueError("Elegí a qué cuenta entró el reintegro.")
        if self.destino == "cuenta" and (self.billetera_id is None or self.resumen):
            raise ValueError("Elegí a qué cuenta entró el reintegro.")
        return self

    def a_donde(self) -> dict[str, str]:
        """Solo lo que se eligió, como se guarda."""
        elegido = {
            "destino": self.destino, "billetera_id": self.billetera_id,
            "monto_pesos": self.monto_pesos, "resumen": self.resumen,
        }
        return {k: str(v) for k, v in elegido.items() if v is not None}


class MiAnotacionPaseIn(_EntradaBase):
    """Cuenta o movimiento propio con el que se anota un pase (también al confirmar)."""

    cuenta_id: Optional[UUID] = None
    transaccion_id: Optional[UUID] = None
    parte_de_transaccion: bool = False

    @model_validator(mode="after")
    def _cuenta_o_transaccion(self) -> MiAnotacionPaseIn:
        if self.cuenta_id is not None and self.transaccion_id is not None:
            raise ValueError("Elegí una cuenta o un movimiento ya cargado, no los dos.")
        if self.parte_de_transaccion and self.transaccion_id is None:
            raise ValueError("Elegí el movimiento del que es parte este pase.")
        return self


class PaseCreateIn(MiAnotacionPaseIn):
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
    mi_rol: str
    personas: int
    mis_saldos: list[MiSaldoRead]
    ultimo_cambio: datetime


class PersonaGrupoRead(BaseModel):
    id: UUID
    nombre: str
    peso: Decimal
    rol: str
    activo: bool
    alias_cobro: Optional[str] = None
    con_acceso: bool = False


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
    mi_rol: str
    aprueba_dueno: bool
    editan: str
    resuelven: str
    por_aprobar: int
    en_duda: int
    ultimo_cambio: datetime
    mis_avisos: str
    mi_alias_cobro: Optional[str] = None
    tiene_anotado: bool
    mi_anotar: str
    por_decidir: int
    personas: list[PersonaGrupoRead]
    monedas: list[MonedaGrupoRead]


class PagadorGastoRead(BaseModel):
    participante_id: UUID
    nombre: str
    monto: Decimal


class PagoAnotadoRead(BaseModel):
    transaccion_id: Optional[UUID] = None
    cuenta_id: Optional[UUID] = None
    monto: Decimal


class MiAnotacionRead(BaseModel):
    estado: str
    transaccion_id: Optional[UUID] = None
    cuenta_id: Optional[UUID] = None
    pagos: list[PagoAnotadoRead] = Field(default_factory=list)
    sin_anotar: Decimal = Decimal("0.00")


class DudaGastoRead(BaseModel):
    participante_id: UUID
    nombre: str
    motivo: Optional[str]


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
    cargado_por_id: UUID
    cargado_por: str
    puedo_editar: bool = False
    duda: Optional[DudaGastoRead] = None
    pagadores: list[PagadorGastoRead]
    mi_parte: Decimal
    mi_anotacion: Optional[MiAnotacionRead] = None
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
    sin_marcar: bool = False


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
    unidades: Optional[int] = None
    consumen: list[ConsumoItemRead]


class SinMarcarRead(BaseModel):
    renglones: int
    monto: Decimal
    entre: list[UUID]
    texto: str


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


class ParteReintegroRead(BaseModel):
    participante_id: UUID
    monto: Decimal


class ReintegroRead(BaseModel):
    monto: Decimal
    participante_id: UUID
    nombre: str
    repartido: bool
    # Sin repartir, lo que pasa mi parte del gasto y quedó como ingreso.
    de_mas: Decimal
    partes: list[ParteReintegroRead]


class ParteAjusteRead(BaseModel):
    participante_id: UUID
    monto: Decimal


class AjusteGastoRead(BaseModel):
    tipo: Literal["descuento", "recargo"]
    monto: Decimal
    compartido: bool
    participante_id: UUID
    nombre: str
    partes: list[ParteAjusteRead]


class GastoDetalleRead(GastoListaItemRead):
    turno: int
    diferencia: Decimal
    sin_marcar: Optional[SinMarcarRead] = None
    partes: list[ParteGastoRead]
    reintegro: Optional[ReintegroRead] = None
    ajuste: Optional[AjusteGastoRead] = None
    items: list[ItemGastoRead]
    historial: list[EventoDivisionRead]


class ParteCalculadaRead(BaseModel):
    participante_id: UUID
    nombre: str
    monto: Decimal
    ajuste: Decimal
    queda: Decimal


class GastoCalculadoRead(BaseModel):
    total: Decimal
    moneda: Moneda
    diferencia: Decimal
    partes: list[ParteCalculadaRead]
    sin_marcar: Optional[SinMarcarRead] = None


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
    tipo: str = "pase"
    cargado_por_id: UUID
    cargado_por: str
    puedo_editar: bool = False
    puedo_confirmar: bool = False
    mi_anotacion: Optional[MiAnotacionRead] = None
    eliminado_en: Optional[datetime]
    eliminado_por: Optional[str]


class SugerenciaCobroRead(BaseModel):
    grupo_id: UUID
    grupo: str
    persona_id: UUID
    persona: str
    de_id: UUID
    a_id: UUID
    pendiente: Decimal
    monto_igual: bool
    texto: str


class HistorialRead(BaseModel):
    total: int
    eventos: list[EventoDivisionRead]
