"""Modelo ORM de vínculo entre metas y cuentas que las respaldan (decisión 14A)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.billetera import Billetera
    from app.models.meta import Meta


class MetaCuenta(Base):
    """Asociación entre una meta y una cuenta (cada cuenta respalda una sola meta)."""

    __tablename__ = "metas_cuentas"
    __table_args__ = (
        Index("ix_metas_cuentas_meta_id", "meta_id"),
        UniqueConstraint("billetera_id", name="uq_metas_cuentas_billetera_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    meta_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("metas.id", ondelete="CASCADE"),
        nullable=False,
    )
    billetera_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("billeteras.id", ondelete="CASCADE"),
        nullable=False,
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    meta: Mapped[Meta] = relationship("Meta")
    billetera: Mapped[Billetera] = relationship("Billetera")

    def __repr__(self) -> str:
        return (
            "MetaCuenta("
            f"id={self.id!r}, "
            f"meta_id={self.meta_id!r}, "
            f"billetera_id={self.billetera_id!r}"
            ")"
        )
