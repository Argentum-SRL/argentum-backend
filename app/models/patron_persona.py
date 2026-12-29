"""Patrones aprendidos por persona y tema; se pueden borrar y rehacer sin perder nada."""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PatronPersona(Base):
    """Fila genérica de patrón aprendido por usuario, tema y clave."""

    __tablename__ = "patrones_persona"
    __table_args__ = (
        UniqueConstraint(
            "usuario_id",
            "tema",
            "clave",
            name="uq_patrones_persona_usuario_tema_clave",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="CASCADE"),
        nullable=False,
    )
    tema: Mapped[str] = mapped_column(String(30), nullable=False)
    clave: Mapped[str] = mapped_column(String(120), nullable=False)
    datos: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    casos: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    hasta_fecha: Mapped[date | None] = mapped_column(Date, nullable=True)
    actualizado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return (
            f"PatronPersona(id={self.id!r}, usuario_id={self.usuario_id!r}, "
            f"tema={self.tema!r}, clave={self.clave!r})"
        )
