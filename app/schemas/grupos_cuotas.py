from datetime import date
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator
from app.schemas.tipos import DecimalJSON
from app.schemas.transaccion import ReintegroRead

class GrupoCuotasResumen(BaseModel):
    id: UUID
    descripcion: str
    monto_total: DecimalJSON
    total_financiado: DecimalJSON
    cantidad_cuotas: int
    cantidad_pagadas: int
    cantidad_pendientes: int
    monto_cuota: DecimalJSON
    proximo_vencimiento: date | None = None
    vencimiento_adelanto: date | None = None
    total_pagado: DecimalJSON
    total_pendiente: DecimalJSON
    # Compra en dólares pagada con pesos: lo que salió hasta ahora y si algo de eso es estimado
    pagado_en_pesos: DecimalJSON | None = None
    pesos_estimados: bool = False
    moneda: str
    tarjeta_id: UUID | None = None
    tarjeta_nombre: str | None = None
    # VG: compra en cuotas sin tarjeta (Mercado Crédito y parecidos) y la cuenta de la que salen
    sin_tarjeta: bool = False
    billetera_nombre: str | None = None
    billetera_id: UUID | None = None
    fecha_compra: date
    transaccion_padre_id: UUID
    tiene_interes: bool
    tasa_interes: DecimalJSON | None = None
    tna: DecimalJSON | None = None
    tea: DecimalJSON | None = None
    cft_estimado: DecimalJSON | None = None
    estado: str = "activo"
    categoria_id: UUID | None = None
    subcategoria_id: UUID | None = None
    # Presupuesto elegido a mano para la compra, o si queda afuera de todos
    presupuesto_id: UUID | None = None
    excluir_presupuestos: bool = False
    suscripcion_id: UUID | None = None
    reintegro: ReintegroRead | None = None
    precio_contado: DecimalJSON | None = None
    detalle_precio_contado: str | None = None

    model_config = ConfigDict(from_attributes=True)

class GrupoCuotasUpdate(BaseModel):
    monto_total_nuevo: DecimalJSON | None = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    precio_contado: DecimalJSON | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    descripcion: str | None = Field(default=None, max_length=300)
    categoria_id: UUID | None = None
    subcategoria_id: UUID | None = None
    tarjeta_id: UUID | None = None
    billetera_id: UUID | None = None
    fecha_referencia: date | None = None
    # VD: compra sin tarjeta; día en que sale la próxima cuota (las siguientes, una por mes)
    proxima_cuota: date | None = None
    # 8.21: van siempre juntos; sin mandarlos, el presupuesto no cambia
    presupuesto_id: UUID | None = None
    excluir_presupuestos: bool = False

    @field_validator("descripcion")
    @classmethod
    def validar_desc(cls, v: str | None) -> str | None:
        if v is not None:
            return v.strip()
        return v

class PlanCuotas(BaseModel):
    cantidad_cuotas: int
    monto_cuota: DecimalJSON
    total_financiado: DecimalJSON
    ultima_cuota: DecimalJSON
    recargo: DecimalJSON | None = None
    recargo_porcentaje: DecimalJSON | None = None

    model_config = ConfigDict(from_attributes=True)

class SimularCuotasResponse(BaseModel):
    tasa_tna: DecimalJSON | None = None
    tna: DecimalJSON | None = None
    tea: DecimalJSON | None = None
    cft_estimado: DecimalJSON | None = None
    planes: list[PlanCuotas]

    model_config = ConfigDict(from_attributes=True)


class TotalCuotasMoneda(BaseModel):
    cuota_mensual: DecimalJSON
    deuda_pendiente: DecimalJSON


TotalesGruposCuotasResponse = dict[str, TotalCuotasMoneda]
