from __future__ import annotations

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, field_validator, model_validator


from app.core.constants import MAX_MONTO_FLOAT

MAX_MONTO = MAX_MONTO_FLOAT


class InstallmentConvenienceRequest(BaseModel):
    precio_contado: float
    precio_total_cuotas: float | None = None
    valor_cuota: float | None = None
    sin_interes: bool = False
    cantidad_cuotas: int
    inflacion_mensual: float | None = None
    tiene_interes: bool = False
    tna: float | None = None
    tna_billetera_inversion: float | None = None
    moneda_contado: Literal["ARS", "USD"] = "ARS"
    moneda_cuotas: Literal["ARS", "USD"] | None = None

    @field_validator('precio_contado')
    @classmethod
    def precio_contado_positivo(cls, v):
        if v <= 0:
            raise ValueError('El precio de contado tiene que ser mayor a 0')
        if v > MAX_MONTO:
            raise ValueError('El precio de contado es más alto que el máximo que se puede cargar')
        return v

    @field_validator('precio_total_cuotas')
    @classmethod
    def precio_cuotas_positivo(cls, v):
        if v is not None:
            if v <= 0:
                raise ValueError('El precio en cuotas tiene que ser mayor a 0')
            if v > MAX_MONTO:
                raise ValueError(
                    'El precio en cuotas es más alto que el máximo que se puede cargar'
                )
        return v

    @field_validator('valor_cuota')
    @classmethod
    def valor_cuota_positivo(cls, v):
        if v is not None:
            if v <= 0:
                raise ValueError('Ingresá un valor de cuota mayor a 0.')
            if v > MAX_MONTO:
                raise ValueError('El valor de cada cuota es muy alto.')
        return v

    @field_validator('cantidad_cuotas')
    @classmethod
    def cuotas_validas(cls, v):
        if v < 1 or v > 120:
            raise ValueError('La cantidad de cuotas tiene que ser un número entero entre 1 y 120')
        return v

    @field_validator('inflacion_mensual')
    @classmethod
    def inflacion_valida(cls, v):
        if v is not None and (v < 0 or v > 100):
            raise ValueError('La inflación mensual estimada tiene que estar entre 0% y 100%')
        return v

    @field_validator('tna')
    @classmethod
    def tna_valida(cls, v):
        if v is not None and (v < 0.1 or v > 3000):
            raise ValueError('La tasa por año tiene que estar entre 0.1% y 3000%')
        return v

    @field_validator('tna_billetera_inversion')
    @classmethod
    def tna_billetera_valida(cls, v):
        if v is not None and (v < 0.1 or v > 3000):
            raise ValueError('La tasa por año de la billetera tiene que estar entre 0.1% y 3000%')
        return v

    @model_validator(mode='after')
    def validar_interes_y_total(self) -> InstallmentConvenienceRequest:
        if self.valor_cuota is not None or self.sin_interes:
            return self
        if not self.tiene_interes:
            if self.precio_total_cuotas is None:
                raise ValueError(
                    'Ingresá el precio total en cuotas si no tiene interés'
                )
        else:
            if self.tna is None:
                raise ValueError(
                    'Ingresá la tasa por año si las cuotas tienen interés'
                )
        return self


class DetalleCuota(BaseModel):
    mes: int
    cuota_nominal: float
    cuota_valor_presente: float


class InstallmentConvenienceResponseData(BaseModel):
    resultado: str  # "conviene_cuotas" | "conviene_contado" | "indiferente"
    precio_contado: float
    precio_total_cuotas_nominal: float
    costo_real_cuotas: float
    ahorro_real: float
    porcentaje_ahorro: float
    monto_cuota: float
    cantidad_cuotas: int
    inflacion_mensual_usada: float
    detalle_por_mes: list[DetalleCuota]
    tiene_interes: bool = False
    tna_usada: float | None = None
    interes_total: float | None = None
    precio_total_cuotas_con_interes: float | None = None
    tna_billetera_inversion_usada: float | None = None
    saldo_final_inversion: float | None = None
    remanente_vpn: float | None = None
    valor_cuota: float | None = None
    extra: float | None = None
    extra_pct: int | None = None
    fuente_inflacion: str | None = None
    inflaciones_usadas: list[float] | None = None
    titulo: str | None = None
    linea_2: str | None = None
    linea_3: str | None = None
    moneda: str = "ARS"
    contado_usado: float | None = None
    cotizacion: float | None = None
    linea_cotizacion: str | None = None
    linea_billetera: str | None = None


class IPCData(BaseModel):
    valor_mensual: float
    fecha_dato: str
    es_estimado: bool
    fuente: str
    ultima_actualizacion: datetime


class CanAffordRequest(BaseModel):
    precio_total: float
    modo: str
    cantidad_cuotas: int = 1
    tiene_interes: bool = False
    tna: float | None = None
    ingreso_manual: float | None = None
    moneda: str | None = None

    @field_validator('precio_total')
    @classmethod
    def precio_positivo(cls, v):
        if v <= 0:
            raise ValueError('El precio de la compra tiene que ser mayor a 0')
        if v > MAX_MONTO:
            raise ValueError('El precio de la compra es más alto que el máximo que se puede cargar')
        return v

    @field_validator('modo')
    @classmethod
    def modo_valido(cls, v):
        v_norm = str(v).lower().strip()
        if v_norm not in ['contado', 'cuotas', 'mensual']:
            raise ValueError('El modo de pago tiene que ser "contado", "cuotas" o "mensual"')
        return v_norm

    @field_validator('cantidad_cuotas')
    @classmethod
    def cuotas_validas(cls, v):
        if v < 1 or v > 120:
            raise ValueError('La cantidad de cuotas tiene que estar entre 1 y 120')
        return v

    @field_validator('ingreso_manual')
    @classmethod
    def ingreso_manual_valido(cls, v):
        if v is not None:
            if v <= 0:
                raise ValueError('El ingreso estimado tiene que ser mayor a 0')
            if v > MAX_MONTO:
                raise ValueError(
                    'El ingreso estimado es más alto que el máximo que se puede cargar'
                )
        return v

    @field_validator('tna')
    @classmethod
    def tna_valida(cls, v):
        if v is not None and (v < 0.1 or v > 3000):
            raise ValueError('La tasa por año tiene que estar entre 0.1% y 3000%')
        return v

    @field_validator('moneda')
    @classmethod
    def moneda_valida(cls, v):
        if v is None:
            return None
        v_norm = str(v).upper().strip()
        if v_norm not in ('ARS', 'USD'):
            raise ValueError('La moneda tiene que ser Pesos o Dólares')
        return v_norm

    @model_validator(mode='after')
    def validar_interes_y_modo(self) -> CanAffordRequest:
        if self.modo == 'cuotas':
            if self.tiene_interes and self.tna is None:
                raise ValueError('Ingresá la tasa por año si las cuotas tienen interés')
        else:
            self.cantidad_cuotas = 1
            self.tiene_interes = False
            self.tna = None
        return self


class CanAffordAhorrosData(BaseModel):
    inversiones: float
    dolares_usd: float
    dolares_en_pesos: float
    metas: float
    apartados: float = 0.0
    total: float


class CanAffordResponseData(BaseModel):
    modo: str
    resultado: str
    motivo: str | None = None
    titulo: str
    linea_principal: str
    lineas_plan: list[str] = []
    linea_ahorros: str | None = None
    ahorros: CanAffordAhorrosData | None = None
    linea_liberacion: str | None = None
    linea_compensar: str | None = None
    linea_frescura: str | None = None
    linea_espera: str | None = None
    linea_cotizacion: str | None = None
    linea_cuentas: str | None = None
    linea_reintegro: str | None = None
    linea_juntar: str | None = None
    linea_peso_cuotas: str | None = None
    libre: float
    precio_total: float
    moneda: str = 'ARS'
    fuente_inflacion: str | None = None


class CanAffordResponse(BaseModel):
    success: bool
    data: CanAffordResponseData


class InflacionEsperadaData(BaseModel):
    valor_mensual: float
    meses: list[float]
    fuente_texto: str
    es_respaldo: bool


class InflacionEsperadaResponse(BaseModel):
    success: bool
    data: InflacionEsperadaData | None = None


class CurrencyFinancialData(BaseModel):
    total_billeteras: float
    cuotas_comprometidas: float
    suscripciones_mensuales: float
    saldo_disponible: float


class FinancialContextResponseData(BaseModel):
    saldo_disponible: float
    carga_mensual_comprometida: float
    ars: CurrencyFinancialData
    usd: CurrencyFinancialData
    ingreso_promedio_mensual: float | None = None
    ingreso_es_estimacion_parcial: bool
    gasto_promedio_variable: float
    ciclos_con_historia: int
    margen_libre_mensual: float | None = None
    usa_dolares: bool = False


class FinancialContextResponse(BaseModel):
    success: bool
    data: FinancialContextResponseData

