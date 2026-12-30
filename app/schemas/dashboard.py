from __future__ import annotations

from decimal import Decimal
from typing import Dict, List, Optional
from uuid import UUID
from pydantic import BaseModel, Field, computed_field

from app.schemas.tipos import DecimalJSON
from app.schemas.transaccion import ReintegroRead


class PeriodoDashboard(BaseModel):
    fecha_inicio: str = Field(..., description="Fecha de inicio del ciclo en formato YYYY-MM-DD")
    fecha_fin: str = Field(..., description="Fecha de fin del ciclo en formato YYYY-MM-DD")
    primera_transaccion: Optional[str] = Field(default=None, description="Fecha de la primera transacción histórica")


class BalanceMoneda(BaseModel):
    ingresos: float = Field(..., ge=0, description="Total de ingresos en el ciclo")
    # Puede ser negativo: en el ciclo te devolvieron más de lo que gastaste
    egresos: float = Field(..., description="Total de egresos en el ciclo")
    balance: float = Field(..., description="Balance neto (ingresos - egresos)")
    variacion_vs_ciclo_anterior: Optional[float] = Field(default=None, description="Porcentaje de variación respecto al ciclo previo")
    linea_metas: Optional[str] = Field(default=None, description="Texto explicativo del aporte neto a metas debajo del balance")


class BalanceDashboard(BaseModel):
    ars: BalanceMoneda
    usd: BalanceMoneda


class DisponibleRealMoneda(BaseModel):
    saldo_billeteras: float = Field(..., description="Saldo total actual en billeteras activas")
    cuotas_proximo_ciclo: float = Field(..., ge=0, description="Cuotas comprometidas a vencer")
    suscripciones_mensuales: float = Field(default=0.0, ge=0, description="Costo equivalente mensual de suscripciones")
    deudas_proximo_ciclo: float = Field(default=0.0, ge=0, description="Lo que debés con fecha hasta el fin del ciclo (7.1 T4)")
    disponible: float = Field(..., description="Saldo disponible real (saldo - cuotas - suscripciones)")


class DisponibleRealDashboard(BaseModel):
    ars: DisponibleRealMoneda
    usd: DisponibleRealMoneda


class CompromisoDisponibleItem(BaseModel):
    id: str
    tipo: str
    nombre: str
    monto: Decimal
    fecha_cobro: str
    monto_usd: Optional[Decimal] = None
    cotizacion: Optional[Decimal] = None
    percepcion: Optional[Decimal] = None



class SaldoDisponibleMoneda(BaseModel):
    saldo_total: Decimal = Field(..., description="Suma de saldo actual de billeteras activas incluidas en el filtro")
    cuotas_pendientes: Decimal = Field(..., ge=0, description="Cuotas con pagada=False y vencimiento <= fin del ciclo actual, excluyendo cubiertas por pago de resumen")
    suscripciones_pendientes: Decimal = Field(..., ge=0, description="Suscripciones activas con próximo cobro <= fin del ciclo actual")
    facturas_pendientes: Decimal = Field(default=Decimal("0.00"), ge=0, description="Facturas pendientes de pago en el ciclo actual")
    deudas_pendientes: Decimal = Field(default=Decimal("0.00"), ge=0, description="Lo que debés con fecha hasta el fin del ciclo, con lo atrasado (7.1 T4)")
    saldo_disponible: Decimal = Field(..., description="Saldo disponible para gastar (saldo_total - cuotas - suscripciones - facturas - deudas)")
    compromisos: List[CompromisoDisponibleItem] = Field(default_factory=list, description="Lista detallada de compromisos descontados del disponible")

    @computed_field
    @property
    def total_compromisos(self) -> Decimal:
        return self.saldo_total - self.saldo_disponible


class SaldoDisponibleDashboard(BaseModel):
    ars: SaldoDisponibleMoneda
    usd: SaldoDisponibleMoneda


class MovimientoDashboard(BaseModel):
    id: str
    descripcion: str
    fecha: str = Field(..., description="Fecha del movimiento en formato YYYY-MM-DD")
    monto: float = Field(..., ge=0, description="Monto del movimiento")
    tipo: str = Field(..., description="Tipo de movimiento: 'ingreso' o 'egreso'")
    moneda: str = Field(..., description="Moneda: 'ARS' o 'USD'")
    billetera_nombre: str
    categoria_nombre: Optional[str] = None
    estado_verificacion: Optional[str] = None
    subcategoria_nombre: Optional[str] = None
    reintegro: Optional[ReintegroRead] = None
    titulo: str = ""
    iconos: List[str] = Field(default_factory=list)
    sentido: Optional[str] = None
    cuenta_como: Optional[str] = None
    reintegro_de_id: Optional[UUID] = None
    tipo_espejo: Optional[str] = None
    monto_dolares: Optional[float] = None
    cuenta_el: Optional[str] = None
    fecha_compra: Optional[str] = None


class PagoDashboard(BaseModel):
    id: str
    nombre: str
    monto: float = Field(..., ge=0, description="Monto a pagar")
    moneda: str = Field(..., description="Moneda: 'ARS' o 'USD'")
    fecha_cobro: str = Field(..., description="Fecha de vencimiento/cobro en formato YYYY-MM-DD")
    dias_restantes: int = Field(..., description="Días restantes hasta la fecha de cobro")
    tipo: str = Field(..., description="Tipo: 'suscripcion', 'cuota', 'resumen_tarjeta', 'factura', 'deuda'")
    color: Optional[str] = None
    red: Optional[str] = None
    billetera_nombre: Optional[str] = None
    billetera_id: Optional[str] = None
    es_vencido: Optional[bool] = False
    factura_id: Optional[str] = None
    estado_factura: Optional[str] = None
    # 7.1 T4: solo en los pagos de deudas (tipo 'deuda')
    deuda_id: Optional[str] = None
    numero_cuota: Optional[int] = None
    es_estimado: Optional[bool] = None


class CategoriaGastoItem(BaseModel):
    categoria_id: Optional[str] = None
    categoria_nombre: str
    monto: float = Field(..., description="Monto real gastado en el ciclo (negativo si te devolvieron más)")


class RestoCategoriasItem(BaseModel):
    cantidad: int
    monto: DecimalJSON
    porcentaje: int


class GastosPorCategoriaDashboard(BaseModel):
    ars: List[CategoriaGastoItem] = Field(default_factory=list, description="Desglose real de gastos en ARS")
    usd: List[CategoriaGastoItem] = Field(default_factory=list, description="Desglose real de gastos en USD")
    total_ars: DecimalJSON = Decimal("0.00")
    total_usd: DecimalJSON = Decimal("0.00")
    resto_ars: Optional[RestoCategoriasItem] = None
    resto_usd: Optional[RestoCategoriasItem] = None


class DashboardResumenResponse(BaseModel):
    periodo: PeriodoDashboard
    balance: BalanceDashboard
    disponible_real: DisponibleRealDashboard
    saldo_disponible: Optional[SaldoDisponibleDashboard] = None
    gastos_por_categoria: GastosPorCategoriaDashboard = Field(
        default_factory=lambda: GastosPorCategoriaDashboard(ars=[], usd=[]),
        description="Desglose de gastos reales acumulados por categoría en el ciclo actual"
    )
    ultimos_movimientos: List[MovimientoDashboard]
    proximos_pagos: List[PagoDashboard]


class CotizacionDolarResponse(BaseModel):
    tipo: str
    nombre: Optional[str] = None
    compra: Optional[float] = Field(default=None, ge=0)
    venta: Optional[float] = Field(default=None, ge=0)
    promedio: Optional[float] = Field(default=None, ge=0)
    moneda: str = "USD"
    fecha_actualizacion: Optional[str] = None
    error: Optional[str] = None


class BilleteraDashboardItem(BaseModel):
    id: str
    nombre: str
    moneda: str
    saldo_actual: float
    saldo_inicial: float = 0.0
    es_principal: bool = False
    es_efectivo: bool = False
    es_inversion: bool = False
    estado: str = "activa"
    fecha_creacion: Optional[str] = None
    bank_id: Optional[str] = None
    tiene_transacciones: bool = False
    nombre_visible: Optional[str] = None
    entidad_efectiva: Optional[str] = None
    contenedor_id: Optional[str] = None
    tipo_cuenta: str = "dia_a_dia"
    proposito_apartado: Optional[str] = None
    pf_monto: Optional[float] = None
    pf_fecha_vencimiento: Optional[str] = None


class FrescuraRead(BaseModel):
    ultima_carga: Optional[str] = None
    dias_sin_cargar: Optional[int] = None
    umbral_dias: int
    intervalos: int
    datos_viejos: bool


class ContratoNumeroRead(BaseModel):
    valor: DecimalJSON
    moneda: str
    base_desde: str
    base_hasta: str
    fecha_corte: str
    cobertura: Optional[int] = None
    frescura: FrescuraRead
    supuestos: List[str]


class ContratoDisponibleRead(BaseModel):
    ars: ContratoNumeroRead
    usd: ContratoNumeroRead


class ResumenCompletoResponse(BaseModel):
    billeteras: List[BilleteraDashboardItem]
    resumen: DashboardResumenResponse
    cotizacion: CotizacionDolarResponse
    saldo_disponible: Optional[SaldoDisponibleDashboard] = None
    frescura: Optional[FrescuraRead] = None
    contrato_disponible: Optional[ContratoDisponibleRead] = None


class SubcategoriaGastoResponse(BaseModel):
    subcategoria_id: str
    subcategoria_nombre: str
    gasto_actual_ciclo: Dict[str, float]


class PeriodoActualResponse(BaseModel):
    fecha_inicio: str
    fecha_fin: str
    ciclo_anterior_inicio: str
    ciclo_anterior_fin: str
