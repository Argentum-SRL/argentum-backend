from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.billetera import (
    EstadoBilletera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.usuario import Moneda
from app.schemas.tipos import DecimalJSON


class BilleteraBase(BaseModel):
    usuario_id: UUID | None = None
    nombre: str = Field(..., min_length=1, max_length=100)
    moneda: Moneda
    saldo_actual: DecimalJSON = Field(default=Decimal("0"), decimal_places=2, max_digits=15)
    saldo_inicial: DecimalJSON = Field(default=Decimal("0"), decimal_places=2, max_digits=15)
    es_principal: bool = False
    es_efectivo: bool = False
    es_inversion: bool = False
    tna: DecimalJSON | None = Field(default=None, ge=Decimal("0"), decimal_places=2, max_digits=6)
    fecha_ultimo_rendimiento: datetime | None = None
    estado: EstadoBilletera = EstadoBilletera.ACTIVA
    bank_id: str | None = Field(default=None, max_length=50)
    nivel_tasa: str | None = Field(default=None, max_length=120)
    fecha_saldo: date | None = None
    tiene_punto_partida: bool = True

    @field_validator("nombre")
    @classmethod
    def validate_nombre(cls, v: str) -> str:
        v_clean = v.strip()
        if not v_clean:
            raise ValueError("El nombre de la billetera no puede estar vacío.")
        return v_clean


class BilleteraCreate(BilleteraBase):
    pass


class BilleteraUpdate(BaseModel):
    nombre: str | None = Field(default=None, min_length=1, max_length=100)
    moneda: Moneda | None = None
    es_principal: bool | None = None
    es_efectivo: bool | None = None
    es_inversion: bool | None = None
    tna: Decimal | None = Field(default=None, ge=Decimal("0"), decimal_places=2, max_digits=6)
    estado: EstadoBilletera | None = None
    bank_id: str | None = Field(default=None, max_length=50)
    nivel_tasa: str | None = Field(default=None, max_length=120)
    tipo_cuenta: TipoCuenta | None = None
    tope_tasa: Decimal | None = Field(
        default=None, ge=Decimal("0"), decimal_places=2, max_digits=15
    )
    pf_monto: Decimal | None = Field(
        default=None, gt=Decimal("0"), decimal_places=2, max_digits=15
    )
    pf_fecha_constitucion: date | None = None
    pf_fecha_vencimiento: date | None = None
    pf_modalidad: ModalidadPlazoFijo | None = None

    @field_validator("nombre")
    @classmethod
    def validate_nombre(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v_clean = v.strip()
        if not v_clean:
            raise ValueError("El nombre de la billetera no puede estar vacío.")
        return v_clean


class BilleteraRead(BilleteraBase):
    id: UUID
    fecha_creacion: datetime
    fecha_saldo_efectiva: date | None = None
    tiene_transacciones: bool = False
    entidad_efectiva: str | None = None
    contenedor_id: UUID | None = None
    tipo_cuenta: TipoCuenta = TipoCuenta.DIA_A_DIA
    proposito_apartado: PropositoApartado | None = None
    principal_de_moneda: bool = False
    orden_en_contenedor: int = 0
    tope_tasa: DecimalJSON | None = None
    pf_monto: DecimalJSON | None = None
    pf_fecha_constitucion: date | None = None
    pf_fecha_vencimiento: date | None = None
    pf_modalidad: ModalidadPlazoFijo | None = None
    nombre_visible: str | None = None
    fecha_tna: date | None = None

    model_config = ConfigDict(from_attributes=True)



class RendimientoEstimadoResponse(BaseModel):
    billetera_id: UUID
    tiene_tna: bool
    tna: DecimalJSON | None = None
    saldo_actual: DecimalJSON
    dias_transcurridos: int | None = None
    fecha_ultimo_rendimiento: datetime | None = None
    rendimiento_estimado: DecimalJSON | None = None
    origen_tasa: str | None = None
    fecha_dato_tasa: date | None = None
    tasa_vieja: bool = False
    tope: DecimalJSON | None = None
    entidad_id: str | None = None
    clave_tasa: str | None = None
    etiqueta_tasa: str | None = None
    tna_automatica: DecimalJSON | None = None
    # Tasa manual (VE): día en que se cargó o confirmó, y si ya pasaron 30 días.
    fecha_tasa_manual: date | None = None
    revisar_tasa: bool = False


class ConfirmarRendimientoRequest(BaseModel):
    monto: Decimal = Field(..., gt=Decimal("0"), decimal_places=2, max_digits=15)
    fecha: datetime | None = None


class TotalesBilleterasResponse(BaseModel):
    """Totales consolidados de billeteras activas calculados en el servidor."""
    total_ars: DecimalJSON
    total_usd: DecimalJSON
    cotizacion_usd: DecimalJSON | None = None
    equivalente_total: DecimalJSON