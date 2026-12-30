from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
)
from app.models.usuario import Moneda
from app.schemas.subcategoria import SubcategoriaRead
from app.schemas.tipos import DecimalJSON


class InfoCuotas(BaseModel):
    cantidad_cuotas: int = Field(ge=1, le=120, description="Cantidad total de cuotas (1 a 120)")
    cuota_inicial: int = Field(default=1, ge=1, le=120, description="Número de cuota inicial")
    tiene_interes: bool = False
    tasa_interes: DecimalJSON | None = Field(default=None, ge=0, le=3000, description="Tasa nominal anual (TNA) %")
    monto_total: DecimalJSON = Field(gt=0, max_digits=15, decimal_places=2, description="Monto base total")
    precio_contado: DecimalJSON | None = Field(
        default=None,
        gt=0,
        max_digits=14,
        decimal_places=2,
        description="Precio de contado opcional",
    )
    proximo_resumen: bool = False

    @model_validator(mode="after")
    def validar_cuotas(self) -> InfoCuotas:
        if self.cuota_inicial > self.cantidad_cuotas:
            raise ValueError("La cuota inicial no puede ser mayor a la cantidad total de cuotas.")
        if self.tiene_interes and self.tasa_interes is not None and self.tasa_interes < 0:
            raise ValueError("La tasa de interés no puede ser negativa.")
        if self.tasa_interes is not None and (self.tasa_interes < Decimal("0") or self.tasa_interes > Decimal("3000")):
            raise ValueError("La tasa de interés por año tiene que estar entre 0 y 3000%.")
        return self


class ReintegroRead(BaseModel):
    estado: Literal["pendiente", "recibido"]
    monto: DecimalJSON
    fecha_recibido: date | None = None
    destino: Literal["resumen", "cuenta"] | None = None
    billetera_id: UUID | None = None
    moneda: Moneda | None = None
    monto_pesos: DecimalJSON | None = None


class ReintegroPayload(BaseModel):
    monto: DecimalJSON | None = None  # no hace falta si volvió en pesos (monto_pesos)
    recibido: bool
    fecha_recibido: date | None = None
    resumen: Literal["pagado", "siguiente"] | None = None
    destino: Literal["resumen", "cuenta"] | None = None
    billetera_id: UUID | None = None
    monto_pesos: DecimalJSON | None = None


class ReintegroResumenRead(BaseModel):
    donde: Literal["pagado", "siguiente"] | None = None
    vencimiento_pagado: date | None = None
    vencimiento_siguiente: date | None = None
    destino: Literal["resumen", "cuenta"] | None = None
    billetera_id: UUID | None = None


class TransaccionBase(BaseModel):
    tipo: TipoTransaccion
    monto: DecimalJSON = Field(max_digits=15, decimal_places=2, description="Monto de la transacción")
    moneda: Moneda
    fecha: date
    descripcion: str | None = Field(default="", max_length=300)
    categoria_id: UUID
    subcategoria_id: UUID | None = None
    metodo_pago: MetodoPago
    billetera_id: UUID
    tarjeta_id: UUID | None = None
    primer_vencimiento_manual: date | None = None
    es_cuota_hija: bool = False
    es_padre_cuotas: bool = False
    grupo_cuotas_id: UUID | None = None
    origen: OrigenTransaccion = OrigenTransaccion.MANUAL
    estado_verificacion: EstadoVerificacionTransaccion | None = None
    pago_resumen_vencimiento: date | None = None
    # Campos de trazabilidad de conversión multimoneda (Etapa 2 y 3C)
    monto_original: DecimalJSON | None = None
    moneda_original: Moneda | None = None
    cotizacion_aplicada: DecimalJSON | None = None
    tipo_dolar_usado: str | None = None
    pago_origen_id: UUID | None = None
    suscripcion_id: UUID | None = None
    movimiento_meta_id: UUID | None = None
    reintegro_esperado: DecimalJSON | None = None
    reintegro_de_id: UUID | None = None
    presupuesto_id: UUID | None = None
    excluir_presupuestos: bool = False


class TransaccionCreate(TransaccionBase):
    monto: DecimalJSON = Field(gt=0, max_digits=15, decimal_places=2, description="Monto mayor a 0")
    info_cuotas: InfoCuotas | None = None
    factura_id: UUID | None = None

    @field_validator("descripcion")
    @classmethod
    def validar_descripcion(cls, v: str | None) -> str:
        return v.strip() if v else ""

    @model_validator(mode="after")
    def validar_coherencia_ingreso_metodo(self) -> TransaccionCreate:
        if self.tipo == TipoTransaccion.INGRESO and self.metodo_pago in (MetodoPago.DEBITO, MetodoPago.CREDITO):
            self.metodo_pago = MetodoPago.TRANSFERENCIA
        return self


CAMPOS_PAGO_RESUMEN = {
    "monto_total_pago",
    "monto_original",
    "diferencia_tipo",
    "diferencia_categoria_id",
    "diferencia_subcategoria_id",
}


class TransaccionUpdate(BaseModel):
    tipo: TipoTransaccion | None = None
    monto: DecimalJSON | None = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    moneda: Moneda | None = None
    fecha: date | None = None
    descripcion: str | None = Field(default=None, max_length=300)
    categoria_id: UUID | None = None
    subcategoria_id: UUID | None = None
    metodo_pago: MetodoPago | None = None
    billetera_id: UUID | None = None
    tarjeta_id: UUID | None = None
    primer_vencimiento_manual: date | None = None
    estado_verificacion: EstadoVerificacionTransaccion | None = None
    pago_resumen_vencimiento: date | None = None
    pago_origen_id: UUID | None = None
    suscripcion_id: UUID | None = None
    movimiento_meta_id: UUID | None = None
    presupuesto_id: UUID | None = None
    excluir_presupuestos: bool | None = None
    # Dólares pagados cuando un pago del resumen en dólares se hizo en pesos
    monto_original: DecimalJSON | None = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    # Lo que se pagó en total, con la diferencia
    monto_total_pago: DecimalJSON | None = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    diferencia_tipo: Literal["cargos_banco", "intereses", "compras_no_cargadas"] | None = None
    diferencia_categoria_id: UUID | None = None
    diferencia_subcategoria_id: UUID | None = None

    @field_validator("descripcion")
    @classmethod
    def validar_descripcion_update(cls, v: str | None) -> str | None:
        if v is not None:
            return v.strip()
        return v

    @model_validator(mode="after")
    def validar_coherencia_ingreso_metodo_update(self) -> TransaccionUpdate:
        if self.tipo == TipoTransaccion.INGRESO and self.metodo_pago in (MetodoPago.DEBITO, MetodoPago.CREDITO):
            self.metodo_pago = MetodoPago.TRANSFERENCIA
        return self


class TransaccionRead(TransaccionBase):
    id: UUID
    usuario_id: UUID
    categoria_id: UUID | None = None
    metodo_pago: MetodoPago | None = None
    fecha_creacion: datetime
    subcategoria: SubcategoriaRead | None = None
    reintegro: ReintegroRead | None = None
    tipo_espejo: str | None = None
    # 7.1 T7b: si la plata es de una deuda, qué parte es y con qué movimiento va (la web abre
    # la deuda en lugar de editar la transacción).
    rol_deuda: str | None = None
    movimiento_deuda_id: UUID | None = None

    model_config = ConfigDict(from_attributes=True)


class GastoParaVincular(BaseModel):
    id: UUID
    descripcion: str
    fecha: date
    monto: DecimalJSON
    disponible: DecimalJSON
    categoria_id: UUID | None = None
    subcategoria_id: UUID | None = None
    categoria_nombre: str | None = None
    subcategoria_nombre: str | None = None
    suscripcion_id: UUID | None = None

    model_config = ConfigDict(from_attributes=True)


class PagoResumenRead(BaseModel):
    monto_total: DecimalJSON
    moneda: Moneda
    diferencia_monto: DecimalJSON
    diferencia_tipo: Literal["cargos_banco", "intereses", "compras_no_cargadas"] | None = None
    diferencia_categoria_id: UUID | None = None
    diferencia_subcategoria_id: UUID | None = None


class QueEsEstaPlataPayload(BaseModel):
    opcion: Literal["me_pagaron", "parte_de_gasto", "paso_por_mi_cuenta"]
    gasto_id: UUID | None = None


class PagoQueSobra(BaseModel):
    pago_id: UUID
    fecha: date
    vencimiento: date
    tarjeta_nombre: str
    moneda: Moneda
    monto_total: DecimalJSON
    monto_necesario: DecimalJSON
    en_pesos: DecimalJSON | None = None
    diferencia_tipo: Literal["cargos_banco", "intereses", "compras_no_cargadas"] | None = None
    diferencia_categoria_id: UUID | None = None
    diferencia_subcategoria_id: UUID | None = None


class PagosQueSobran(BaseModel):
    pagos: list[PagoQueSobra]


class PagoReal(BaseModel):
    pago_id: UUID
    monto_total: DecimalJSON = Field(ge=0, max_digits=15, decimal_places=2)


class EliminarCompraPayload(BaseModel):
    pagos: list[PagoReal] = Field(default_factory=list)
    diferencia_tipo: Literal["cargos_banco", "intereses", "compras_no_cargadas"] | None = None
    diferencia_categoria_id: UUID | None = None
    diferencia_subcategoria_id: UUID | None = None
