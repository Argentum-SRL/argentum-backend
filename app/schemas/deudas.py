"""
Esquemas de la API de deudas (7.1 T0 lectura; T1 altas, pagos y cambios de lo que se debe; T2
te deben, gastos compartidos, cobros y perdón; T3 descubierto y saldos negativos; T8a plan para
salir, ¿me falta plata? y atrasos explicados).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.usuario import Moneda
from app.schemas.transaccion import TransaccionCreate

# Tope de un monto (Numeric(15, 2)); los demás controles y sus textos están en el servicio.
MONTO_MAXIMO = Decimal("9999999999999")


class PagoPendienteRead(BaseModel):
    deuda_id: UUID
    nombre: str
    sentido: str
    tipo: str
    moneda: str
    numero_cuota: Optional[int] = None
    fecha: date
    monto: Decimal
    es_estimado: bool
    atrasado: bool
    dias_atraso: int
    billetera_id: Optional[UUID] = None
    billetera_nombre: Optional[str] = None
    grupo_id: Optional[UUID] = None


class DeudaResumenRead(BaseModel):
    id: UUID
    sentido: str
    tipo: str
    nombre: str
    moneda: str
    saldo: Decimal
    falta_pagar: Optional[Decimal] = None
    cantidad_cuotas: Optional[int] = None
    cuotas_pagas: int
    proximo: Optional[PagoPendienteRead] = None
    cuotas_atrasadas: int
    dias_atraso: int
    situacion_bcra: Optional[int] = None
    es_estimado: bool
    tna: Optional[Decimal] = None
    costo_mensual: Optional[Decimal] = None
    grupo_id: Optional[UUID] = None


class ResumenDeudasRead(BaseModel):
    hoy: date
    debes: list[DeudaResumenRead]
    te_deben: list[DeudaResumenRead]
    total_debes: dict[str, Decimal]
    total_te_deben: dict[str, Decimal]
    pagos_proximos: list[PagoPendienteRead]
    con_atraso: int


class DeudaCerradaRead(BaseModel):
    """Una deuda que ya terminó (7.1 T7a): saldada o perdonada, con su total y su cierre."""

    id: UUID
    sentido: str
    tipo: str
    nombre: str
    moneda: str
    estado: str
    monto: Decimal
    fecha_cierre: Optional[date] = None


class CuotaEstimadaRead(BaseModel):
    """Cuota estimada de un préstamo en pesos con la tasa promedio del BCRA."""

    hay_dato: bool
    cuota: Optional[Decimal] = None
    total: Optional[Decimal] = None
    costo_total: Optional[Decimal] = None
    tna: Optional[Decimal] = None
    es_estimado: bool = True


# ---------------------------------------------------------------------------
# T1: altas, pagos y cambios de lo que se debe
# ---------------------------------------------------------------------------


class PrestamoCreate(BaseModel):
    """Préstamo de banco, billetera o financiera: lo recibido y la cantidad de cuotas."""

    nombre: str = Field(max_length=200)
    monto: Decimal = Field(le=MONTO_MAXIMO)
    cuotas: int
    moneda: Moneda = Moneda.ARS
    billetera_id: Optional[UUID] = None
    fecha: Optional[date] = None
    fecha_primer_vencimiento: Optional[date] = None
    cuota: Optional[Decimal] = Field(default=None, le=MONTO_MAXIMO)
    entidad_id: Optional[str] = Field(default=None, max_length=40)
    nota: Optional[str] = Field(default=None, max_length=1000)


class DeudaPersonaCreate(BaseModel):
    """Te prestó una persona: sin interés."""

    nombre: str = Field(max_length=200)
    monto: Decimal = Field(le=MONTO_MAXIMO)
    moneda: Moneda = Moneda.ARS
    billetera_id: Optional[UUID] = None
    fecha: Optional[date] = None
    fecha_acordada: Optional[date] = None
    nota: Optional[str] = Field(default=None, max_length=1000)


class AdelantoCreate(BaseModel):
    """Adelanto de sueldo: se descuenta el próximo día de cobro."""

    nombre: str = Field(max_length=200)
    monto: Decimal = Field(le=MONTO_MAXIMO)
    billetera_id: Optional[UUID] = None
    moneda: Moneda = Moneda.ARS
    fecha: Optional[date] = None
    fecha_cobro: Optional[date] = None
    nota: Optional[str] = Field(default=None, max_length=1000)


class DeudaUpdate(BaseModel):
    """Cambios de una deuda: solo se aplican los campos que vienen."""

    nombre: Optional[str] = Field(default=None, max_length=200)
    nota: Optional[str] = Field(default=None, max_length=1000)
    fecha_acordada: Optional[date] = None
    fecha_cobro: Optional[date] = None
    billetera_id: Optional[UUID] = None


class CuotaRealIn(BaseModel):
    """La cuota real de un préstamo (primer débito o la que dice la persona)."""

    cuota: Decimal = Field(le=MONTO_MAXIMO)


class PagoDeudaIn(BaseModel):
    """Un pago: devolución a una persona o cuota de un préstamo (sin monto, la del plan)."""

    monto: Optional[Decimal] = Field(default=None, le=MONTO_MAXIMO)
    fecha: Optional[date] = None
    billetera_id: Optional[UUID] = None
    numero_cuota: Optional[int] = None
    nota: Optional[str] = Field(default=None, max_length=1000)


class CancelarDeudaIn(BaseModel):
    """Terminar una deuda antes: sin monto, lo que falta devolver."""

    monto: Optional[Decimal] = Field(default=None, le=MONTO_MAXIMO)
    fecha: Optional[date] = None
    billetera_id: Optional[UUID] = None


class CuotaDetalleRead(BaseModel):
    numero: int
    fecha: Optional[date] = None
    total: Decimal
    capital: Decimal
    costo: Decimal
    estado: str
    pagado: Optional[Decimal] = None
    dias_atraso: int


class MovimientoDeudaRead(BaseModel):
    id: UUID
    tipo: str
    fecha: date
    monto_capital: Decimal
    monto_costo: Decimal
    numero_cuota: Optional[int] = None
    nota: Optional[str] = None
    automatico: bool
    futuro: bool


class ExplicacionAtrasoRead(BaseModel):
    """Qué significa el atraso y qué hacer (7.1 T8a)."""

    dias: int
    situacion: Optional[int] = None
    titulo: str
    texto: str
    que_hacer: str
    hasta: Optional[date] = None


class DetalleDeudaRead(BaseModel):
    """Una deuda: cómo está hoy, su plan de cuotas y todo lo anotado."""

    resumen: DeudaResumenRead
    estado: str
    billetera_id: Optional[UUID] = None
    entidad_id: Optional[str] = None
    capital: Optional[Decimal] = None
    cuota_informada: Optional[Decimal] = None
    origen_tasa: Optional[str] = None
    fecha_inicio: date
    fecha_primer_vencimiento: Optional[date] = None
    fecha_acordada: Optional[date] = None
    fecha_cierre: Optional[date] = None
    nota: Optional[str] = None
    cuotas: list[CuotaDetalleRead]
    movimientos: list[MovimientoDeudaRead]
    atraso: Optional[ExplicacionAtrasoRead] = None
    valor_hoy: Optional[Decimal] = None


# ---------------------------------------------------------------------------
# T2: te deben, gastos compartidos, cobros y perdón
# ---------------------------------------------------------------------------


class PrestadoCreate(BaseModel):
    """Le prestaste plata a una persona: sale de la cuenta (no es gasto) y queda Te deben."""

    nombre: str = Field(max_length=200)
    monto: Decimal = Field(le=MONTO_MAXIMO)
    moneda: Moneda = Moneda.ARS
    billetera_id: Optional[UUID] = None
    fecha: Optional[date] = None
    fecha_acordada: Optional[date] = None
    nota: Optional[str] = Field(default=None, max_length=1000)


class ParteGastoIn(BaseModel):
    """Una persona de un gasto compartido; sin monto, se reparte en partes iguales."""

    nombre: str = Field(max_length=200)
    monto: Optional[Decimal] = Field(default=None, le=MONTO_MAXIMO)


class GastoCompartidoIn(BaseModel):
    """Repartir un gasto ya anotado (transaccion_id) o uno nuevo (gasto)."""

    transaccion_id: Optional[UUID] = None
    gasto: Optional[TransaccionCreate] = None
    personas: list[ParteGastoIn] = Field(default_factory=list, max_length=50)


class GastoCompartidoRead(BaseModel):
    """Cómo quedó el gasto: tu parte (lo único que es gasto) y lo que te debe cada persona."""

    transaccion_id: UUID
    mi_parte: Decimal
    deudas: list[DeudaResumenRead]


class VistaRepartoIn(BaseModel):
    """Cómo quedaría un gasto repartido, antes de guardarlo (7.1 T7b)."""

    monto: Decimal = Field(gt=0, le=MONTO_MAXIMO)
    personas: list[ParteGastoIn] = Field(default_factory=list, max_length=50)


class VistaRepartoRead(BaseModel):
    """Tu parte (lo único que es gasto) y la de cada persona, en el orden en que vinieron."""

    mi_parte: Decimal
    partes: list[Decimal]


class CobroIn(BaseModel):
    """"Me devolvió plata que me debía": de quién es la plata que entró."""

    transaccion_id: UUID
    deuda_id: Optional[UUID] = None
    nombre: Optional[str] = Field(default=None, max_length=200)


class PerdonIn(BaseModel):
    """Perdonar lo que falta; familiar=True lo anota en Ayuda familiar en vez de Regalos."""

    fecha: Optional[date] = None
    familiar: bool = False


# ---------------------------------------------------------------------------
# T3: descubierto y saldos negativos
# ---------------------------------------------------------------------------


class DescubiertoIn(BaseModel):
    """Respuesta a "¿Tu banco te deja quedar en negativo?": si, no o no_se."""

    respuesta: str = Field(max_length=10)


class CuentaDescubiertoRead(BaseModel):
    """Cómo está una billetera: pregunta, descubierto, falta_anotar o al_dia."""

    billetera_id: UUID
    nombre: str
    moneda: str
    saldo: Decimal
    estado: str
    respuesta: Optional[str] = None
    puede_tener_descubierto: bool
    deuda_id: Optional[UUID] = None
    usado: Decimal
    tna: Optional[Decimal] = None
    costo_mensual: Optional[Decimal] = None
    es_estimado: bool
    texto: str


class RecordatorioRead(BaseModel):
    """Algo que vence (7.1 T5): para pagar (tarjeta, cuota, factura, deuda) o para cobrar."""

    id: str
    tipo: str
    sentido: str
    nombre: str
    monto: float
    moneda: str
    fecha: date
    dias_restantes: int
    atrasado: bool
    es_estimado: bool
    cuenta: Optional[str] = None
    deuda_id: Optional[str] = None
    numero_cuota: Optional[int] = None
    deep_link: str


class RecordatoriosRead(BaseModel):
    """Todo lo que vence en los próximos días, con lo atrasado primero."""

    hoy: date
    dias: int
    items: list[RecordatorioRead]


# ---------------------------------------------------------------------------
# T8a: plan para salir y ¿me falta plata?
# ---------------------------------------------------------------------------


class AtrasadaRead(BaseModel):
    deuda_id: UUID
    nombre: str
    monto: Decimal
    dias_atraso: int


class PasoPlanRead(BaseModel):
    deuda_id: UUID
    nombre: str
    tipo: str
    saldo: Decimal
    motivo: str
    termina: Optional[date] = None


class CaminoRead(BaseModel):
    """Un orden para pagar: cara (la más cara primero) o chica (la más chica primero)."""

    modo: str
    titulo: str
    detalle: str
    termina: Optional[date] = None
    ahorro: Optional[Decimal] = None
    meses_antes: Optional[int] = None
    texto: Optional[str] = None
    pasos: list[PasoPlanRead]


class PlanSalidaRead(BaseModel):
    """Lo atrasado, cómo viene la persona y los caminos con lo que ponga de más por mes."""

    moneda: str
    monedas: list[str]
    extra: Decimal
    extra_sugerido: Optional[Decimal] = None
    te_queda: Optional[Decimal] = None
    al_dia: list[AtrasadaRead]
    total_al_dia: Decimal
    como_venis: Optional[str] = None
    caminos: list[CaminoRead]
    es_estimado: bool


class SalidaRead(BaseModel):
    """Una forma de conseguir la plata; costo vacío si no hay dato o no alcanza."""

    clave: str
    titulo: str
    texto: str
    costo: Optional[Decimal] = None
    cuota: Optional[Decimal] = None
    cuotas: Optional[int] = None
    alcanza: bool
    aviso: Optional[str] = None


class FaltaPlataRead(BaseModel):
    """Las salidas para un monto y un plazo, de la que menos cuesta a la que más."""

    monto: Decimal
    plazo: int
    hasta: date
    salidas: list[SalidaRead]
    hay_dato: bool
