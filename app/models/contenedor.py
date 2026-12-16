"""Modelo ORM de contenedores de cuentas (billeteras visibles para la persona)."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import Boolean, DateTime, Enum as SAEnum, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.billetera import Billetera
    from app.models.usuario import Usuario


class OrigenContenedor(str, Enum):
    """Origen con el que se creó el contenedor."""

    MIGRACION = "migracion"
    UNION_AUTOMATICA = "union_automatica"
    ALTA = "alta"
    SEPARADA = "separada"


class Contenedor(Base):
    """Billetera que ve la persona (banco, billetera virtual, broker o efectivo)."""

    __tablename__ = "contenedores"
    __table_args__ = (
        Index("ix_contenedores_usuario_id", "usuario_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("usuarios.id"), nullable=False
    )
    nombre: Mapped[str] = mapped_column(String(100), nullable=False)
    entidad_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    es_efectivo: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    orden: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    origen: Mapped[OrigenContenedor] = mapped_column(
        SAEnum(
            OrigenContenedor,
            values_callable=lambda obj: [e.value for e in obj],
            name="origen_contenedor_enum",
        ),
        nullable=False,
    )
    aviso_union_pendiente: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    usuario: Mapped[Usuario] = relationship("Usuario")
    cuentas: Mapped[list[Billetera]] = relationship(
        "Billetera",
        back_populates="contenedor",
        order_by="Billetera.orden_en_contenedor",
    )

    @property
    def estado(self) -> str:
        """El estado vive solo en las cuentas: activa si hay alguna activa."""
        for cuenta in self.cuentas:
            est = cuenta.estado.value if hasattr(cuenta.estado, "value") else cuenta.estado
            if est == "activa":
                return "activa"
        return "archivada"

    def __repr__(self) -> str:
        return (
            "Contenedor("
            f"id={self.id!r}, "
            f"usuario_id={self.usuario_id!r}, "
            f"nombre={self.nombre!r}, "
            f"origen={self.origen.value!r}"
            ")"
        )
