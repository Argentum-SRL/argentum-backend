"""Respuestas de la persona a preguntas sobre sus cobros (paso S4)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

TIPOS_RESPUESTA_COBRO = (
    "cobro",
    "cambio_monto",
    "cambio_fecha",
    "ofrecer_modo",
)


class RespuestaCobro(Base):
    """Pregunta mostrada y respuesta guardada sobre cobros de una persona."""

    __tablename__ = "respuestas_cobro"
    __table_args__ = (
        CheckConstraint(
            "tipo IN ('cobro', 'cambio_monto', 'cambio_fecha', 'ofrecer_modo')",
            name="ck_respuestas_cobro_tipo",
        ),
        UniqueConstraint(
            "usuario_id",
            "tipo",
            "clave",
            name="uq_respuestas_cobro_usuario_tipo_clave",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="CASCADE"),
        nullable=False,
    )
    tipo: Mapped[str] = mapped_column(String(20), nullable=False)
    clave: Mapped[str] = mapped_column(String(160), nullable=False)
    respuesta: Mapped[str | None] = mapped_column(String(20), nullable=True)
    preguntada_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    respondida_en: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    volver_a_preguntar: Mapped[date | None] = mapped_column(Date, nullable=True)

    def __repr__(self) -> str:
        return (
            f"RespuestaCobro(id={self.id!r}, usuario_id={self.usuario_id!r}, "
            f"tipo={self.tipo!r}, clave={self.clave!r}, respuesta={self.respuesta!r})"
        )
