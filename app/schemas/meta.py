from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID
from typing import Dict, List

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

from app.models.meta import EstadoMeta
from app.models.usuario import Moneda
from app.schemas.meta_cuentas import MetaCuentaRead
from app.schemas.movimiento_meta import MovimientoMetaRead
from app.schemas.tipos import DecimalJSON


class MetaBase(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=100)
    monto_objetivo: DecimalJSON = Field(..., gt=Decimal("0"), le=Decimal("9999999999999.99"))
    moneda: Moneda
    monto_actual: DecimalJSON = Field(default=Decimal("0"), ge=Decimal("0"), le=Decimal("9999999999999.99"))
    fecha_limite: date | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    nota: str | None = Field(default=None, max_length=1000)
    estado: EstadoMeta = EstadoMeta.ACTIVA

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("El nombre de la meta no puede estar vacío.")
        if len(s) > 100:
            raise ValueError("El nombre de la meta no puede superar los 100 caracteres.")
        return s

    @field_validator("monto_objetivo", "monto_actual")
    @classmethod
    def validar_monto(cls, v: Decimal) -> Decimal:
        if v.as_tuple().exponent < -2:
            raise ValueError("El monto no puede tener más de 2 decimales.")
        return v

    @field_validator("nota")
    @classmethod
    def validar_nota(cls, v: str | None) -> str | None:
        if v is not None:
            s = v.strip()
            return s if s else None
        return None


class MetaCreate(MetaBase):
    pass


class MetaUpdate(BaseModel):
    nombre: str | None = Field(default=None, min_length=1, max_length=100)
    monto_objetivo: DecimalJSON | None = Field(default=None, gt=Decimal("0"), le=Decimal("9999999999999.99"))
    moneda: Moneda | None = None
    fecha_limite: date | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    nota: str | None = Field(default=None, max_length=1000)
    estado: EstadoMeta | None = None

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, v: str | None) -> str | None:
        if v is not None:
            s = v.strip()
            if not s:
                raise ValueError("El nombre de la meta no puede estar vacío.")
            if len(s) > 100:
                raise ValueError("El nombre de la meta no puede superar los 100 caracteres.")
            return s
        return None

    @field_validator("monto_objetivo")
    @classmethod
    def validar_monto_objetivo(cls, v: Decimal | None) -> Decimal | None:
        if v is not None:
            if v <= Decimal("0"):
                raise ValueError("El monto objetivo tiene que ser mayor a cero.")
            if v.as_tuple().exponent < -2:
                raise ValueError("El monto no puede tener más de 2 decimales.")
        return v

    @field_validator("nota")
    @classmethod
    def validar_nota(cls, v: str | None) -> str | None:
        if v is not None:
            s = v.strip()
            return s if s else None
        return None


class MetaRead(MetaBase):
    id: UUID
    usuario_id: UUID
    fecha_creacion: datetime
    movimientos: List[MovimientoMetaRead] = []
    avance: DecimalJSON | None = None
    aportado_fuera: DecimalJSON | None = None
    cuentas: list[MetaCuentaRead] = []
    pregunta_aportes_viejos: bool = False

    model_config = ConfigDict(from_attributes=True)

    @computed_field
    @property
    def restante(self) -> DecimalJSON:
        base = self.avance if self.avance is not None else self.monto_actual
        diff = Decimal(str(self.monto_objetivo)) - Decimal(str(base))
        return max(Decimal("0.00"), diff).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    @computed_field
    @property
    def excedente(self) -> DecimalJSON:
        base = self.avance if self.avance is not None else self.monto_actual
        diff = Decimal(str(base)) - Decimal(str(self.monto_objetivo))
        return max(Decimal("0.00"), diff).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )


class SimularMovimientoMetaResponse(BaseModel):
    monto_en_moneda_meta: DecimalJSON
    cotizacion: DecimalJSON | None = None
    monto_actual_despues: DecimalJSON
    porcentaje_despues: int


class TotalMetasMoneda(BaseModel):
    objetivo: DecimalJSON
    ahorrado: DecimalJSON


TotalesMetasResponse = Dict[str, TotalMetasMoneda]