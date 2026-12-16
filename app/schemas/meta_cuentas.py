"""Esquemas de cuentas unidas a metas y pases entre cuentas (fase V3b)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from dateutil.relativedelta import relativedelta
from pydantic import BaseModel, Field, model_validator

from app.models.billetera import TipoCuenta
from app.models.movimiento_meta import TipoMovimientoMeta
from app.models.usuario import Moneda
from app.schemas.tipos import DecimalJSON
from app.utils.fecha import hoy_argentina


class MetaCuentaRead(BaseModel):
    """Cuenta activa vinculada a una meta."""

    billetera_id: UUID
    nombre_visible: str
    moneda: Moneda
    saldo_actual: DecimalJSON
    tipo_cuenta: TipoCuenta
    es_plazo_fijo: bool


class CuentasParaUnirRead(BaseModel):
    """Cuentas elegibles para unir a una meta y datos sobre aportes previos."""

    pregunta_aportes_viejos: bool
    aportado_fuera: DecimalJSON
    cuentas: list[MetaCuentaRead]


class UnirCuentaBody(BaseModel):
    """Datos para unir una cuenta existente a una meta."""

    billetera_id: UUID
    plata_ya_en_cuenta: bool | None = None


class MetaPaseBody(BaseModel):
    """Datos para registrar un pase de plata entre una cuenta y una meta."""

    tipo: TipoMovimientoMeta
    billetera_id: UUID
    cuenta_meta_id: UUID | None = None
    monto: Decimal = Field(..., gt=0, max_digits=15, decimal_places=2)
    monto_destino: Decimal | None = Field(
        default=None, gt=0, max_digits=15, decimal_places=2
    )
    cotizacion: Decimal | None = Field(
        default=None, gt=0, max_digits=15, decimal_places=4
    )
    fecha: date

    @model_validator(mode="after")
    def validar_fecha(self) -> MetaPaseBody:
        """Valida que la fecha del pase no sea futura ni mayor a 2 años atrás."""
        hoy = hoy_argentina()
        if self.fecha > hoy:
            raise ValueError("La fecha del pase no puede ser futura.")
        hace_dos_anios = hoy - relativedelta(years=2)
        if self.fecha < hace_dos_anios:
            raise ValueError(
                "La fecha del pase no puede ser de hace más de 2 años."
            )
        return self
