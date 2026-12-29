"""Fechas en que arranca cada mes cuando la persona elige seguir al cobro (S3)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

ORIGENES_INICIO_MES = ("cobro", "siempre", "persona")


class InicioMes(Base):
    """Comienzo registrado de un mes de la persona (por cobro, día de siempre o mano)."""

    __tablename__ = "inicios_mes"
    __table_args__ = (
        CheckConstraint(
            "origen IN ('cobro', 'siempre', 'persona')",
            name="ck_inicios_mes_origen",
        ),
        UniqueConstraint(
            "usuario_id",
            "fecha",
            name="uq_inicios_mes_usuario_fecha",
        ),
        Index(
            "ix_inicios_mes_transaccion_id",
            "transaccion_id",
            postgresql_where=text("transaccion_id IS NOT NULL"),
            sqlite_where=text("transaccion_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="CASCADE"),
        nullable=False,
    )
    fecha: Mapped[date] = mapped_column(Date, nullable=False)
    origen: Mapped[str] = mapped_column(String(10), nullable=False)
    transaccion_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("transacciones.id", ondelete="SET NULL"),
        nullable=True,
    )
    creado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return (
            f"InicioMes(id={self.id!r}, usuario_id={self.usuario_id!r}, "
            f"fecha={self.fecha!r}, origen={self.origen!r})"
        )
