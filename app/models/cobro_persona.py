"""Cobros declarados o ajustados por cada persona (paso S2 de sueldos y ciclos)."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

FORMAS_COBRO = (
    "mes",
    "quincena",
    "semana",
    "cada_14",
    "dia_o_trabajo",
    "sin_fecha",
)
ESTADOS_COBRO = ("activo", "terminado", "no_es_fijo")
MONEDAS_COBRO = ("ARS", "USD")


class CobroPersona(Base):
    """Forma y fecha de un cobro de la persona; manda sobre lo aprendido."""

    __tablename__ = "cobros_persona"
    __table_args__ = (
        CheckConstraint(
            "forma IN ('mes', 'quincena', 'semana', 'cada_14', 'dia_o_trabajo', 'sin_fecha')",
            name="ck_cobros_persona_forma",
        ),
        CheckConstraint(
            "estado IN ('activo', 'terminado', 'no_es_fijo')",
            name="ck_cobros_persona_estado",
        ),
        CheckConstraint(
            "moneda IN ('ARS', 'USD')",
            name="ck_cobros_persona_moneda",
        ),
        CheckConstraint(
            "(desde_dia IS NULL AND hasta_dia IS NULL) OR "
            "(desde_dia BETWEEN 1 AND 31 AND hasta_dia BETWEEN 1 AND 31)",
            name="ck_cobros_persona_dias",
        ),
        CheckConstraint(
            "dia_semana IS NULL OR dia_semana BETWEEN 0 AND 6",
            name="ck_cobros_persona_dia_semana",
        ),
        Index("ix_cobros_persona_usuario_id", "usuario_id"),
        Index(
            "uq_cobros_persona_arranca_mes",
            "usuario_id",
            unique=True,
            postgresql_where=text("arranca_mes AND estado = 'activo'"),
            sqlite_where=text("arranca_mes AND estado = 'activo'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="CASCADE"),
        nullable=False,
    )
    nombre: Mapped[str | None] = mapped_column(String(40), nullable=True)
    forma: Mapped[str] = mapped_column(String(20), nullable=False)
    regla: Mapped[str | None] = mapped_column(String(30), nullable=True)
    ajuste: Mapped[str | None] = mapped_column(String(10), nullable=True)
    desde_dia: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hasta_dia: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dia_semana: Mapped[int | None] = mapped_column(Integer, nullable=True)
    moneda: Mapped[str] = mapped_column(
        String(3), nullable=False, default="ARS", server_default="ARS"
    )
    categoria_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("categorias.id", ondelete="SET NULL"),
        nullable=True,
    )
    subcategoria_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("subcategorias.id", ondelete="SET NULL"),
        nullable=True,
    )
    arranca_mes: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    estado: Mapped[str] = mapped_column(
        String(20), nullable=False, default="activo", server_default="activo"
    )
    fecha_dicha: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    junto_con_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("cobros_persona.id", ondelete="SET NULL"),
        nullable=True,
    )
    creado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    actualizado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return (
            f"CobroPersona(id={self.id!r}, usuario_id={self.usuario_id!r}, "
            f"forma={self.forma!r}, estado={self.estado!r})"
        )
