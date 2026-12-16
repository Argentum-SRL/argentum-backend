"""Esquemas Pydantic de contenedores de cuentas (billeteras visibles, fase V3a)."""
from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.schemas.billetera import BilleteraRead
from app.schemas.tipos import DecimalJSON


class ContenedorRead(BaseModel):
    """Billetera visible para la persona con sus cuentas y totales por moneda."""

    id: UUID
    nombre: str
    entidad_id: str | None = None
    es_efectivo: bool
    orden: int
    origen: str
    aviso_union_pendiente: bool
    estado: str
    puede_separar: bool
    total_ars: DecimalJSON
    total_usd: DecimalJSON
    cuentas: list[BilleteraRead]


class ContenedorNombreBody(BaseModel):
    """Cuerpo para renombrar una billetera."""

    nombre: str = Field(..., min_length=1, max_length=100)

    @field_validator("nombre")
    @classmethod
    def validate_nombre(cls, v: str) -> str:
        """Limpia espacios y rechaza nombres vacíos."""
        v_clean = v.strip()
        if not v_clean:
            raise ValueError("El nombre de la billetera no puede estar vacío.")
        return v_clean


class OrdenBody(BaseModel):
    """Lista ordenada de identificadores para reordenar billeteras o cuentas."""

    ids: list[UUID] = Field(..., min_length=1)


class PrincipalBody(BaseModel):
    """Cuenta elegida como principal de su moneda dentro de la billetera."""

    billetera_id: UUID


class MoverCuentaBody(BaseModel):
    """Destino al mover una cuenta a otra billetera o a una billetera nueva."""

    billetera_id: UUID
    contenedor_id: UUID | None = None
    nombre: str | None = Field(default=None, max_length=100)
