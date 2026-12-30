from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from uuid import UUID, uuid4
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.usuario import Usuario
    from app.models.billetera import Billetera
    from app.models.fecha_resumen_tarjeta import FechaResumenTarjeta

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, Enum as SAEnum, ForeignKey, Numeric, String, Integer, Index, text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.usuario import Moneda


class RedTarjeta(str, Enum):
    VISA = "visa"
    MASTERCARD = "mastercard"
    AMEX = "amex"
    NARANJA = "naranja"
    CABAL = "cabal"
    OTRO = "otro"


class EstadoTarjeta(str, Enum):
    ACTIVA = "activa"
    ARCHIVADA = "archivada"


class TarjetaCredito(Base):
    __tablename__ = "tarjetas_credito"
    __table_args__ = (
        Index("ix_tarjetas_credito_usuario_id", "usuario_id"),
        Index("ix_tarjetas_credito_billetera_id", "billetera_id"),
        Index("ix_tarjetas_credito_estado", "estado"),
        CheckConstraint(
            "debito_automatico_monto IN ('total', 'minimo')",
            name="ck_tarjetas_credito_debito_automatico_monto",
        ),
        CheckConstraint(
            "debito_automatico_dolares IN ('pesos', 'dolares', 'no')",
            name="ck_tarjetas_credito_debito_automatico_dolares",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("usuarios.id"), nullable=False
    )
    billetera_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("billeteras.id"), nullable=False
    )
    nombre: Mapped[str] = mapped_column(String(100), nullable=False)
    apodo: Mapped[str | None] = mapped_column(String(50), nullable=True)

    red: Mapped[RedTarjeta] = mapped_column(
        SAEnum(RedTarjeta, values_callable=lambda obj: [e.value for e in obj], name="red_tarjeta_enum"),
        nullable=False,
        default=RedTarjeta.VISA,
    )
    dia_cierre: Mapped[int] = mapped_column(Integer, nullable=False)
    dia_vencimiento: Mapped[int] = mapped_column(Integer, nullable=False)
    limite_credito: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    moneda: Mapped[Moneda] = mapped_column(
        SAEnum(Moneda, values_callable=lambda obj: [e.value for e in obj], name="moneda_enum"),
        nullable=False,
        default=Moneda.ARS,
    )
    estado: Mapped[EstadoTarjeta] = mapped_column(
        SAEnum(EstadoTarjeta, values_callable=lambda obj: [e.value for e in obj], name="estado_tarjeta_enum"),
        nullable=False,
        default=EstadoTarjeta.ACTIVA,
    )
    color: Mapped[str | None] = mapped_column(String(7), nullable=True)
    # Reglas reales de cierre y vencimiento (fase 5a)
    regla_cierre: Mapped[str] = mapped_column(
        String(20), nullable=False, default="dia_fijo", server_default="dia_fijo"
    )
    semana_cierre: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dia_semana_cierre: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dias_hasta_vencimiento: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Etapa 3C: Porcentaje de percepción sobre consumos en moneda extranjera al pesificar (ej. 30 para 30%).
    # IMPORTANTE: Es un porcentaje, no un factor (se almacena 30.00, no 0.30 ni 1.30).
    percepcion_moneda_extranjera: Mapped[Decimal] = mapped_column(
        Numeric(5, 2),
        nullable=False,
        default=Decimal("30.00"),
        server_default="30.00",
    )
    debito_automatico: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    debito_automatico_monto: Mapped[str] = mapped_column(
        String(10), nullable=False, default="total", server_default="total"
    )
    debito_automatico_billetera_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "billeteras.id",
            ondelete="SET NULL",
            name="fk_tarjetas_credito_debito_automatico_billetera_id",
        ),
        nullable=True,
    )
    debito_automatico_dolares: Mapped[str] = mapped_column(
        String(10), nullable=False, default="pesos", server_default="pesos"
    )
    debito_automatico_billetera_usd_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "billeteras.id",
            ondelete="SET NULL",
            name="fk_tarjetas_credito_debito_automatico_billetera_usd_id",
        ),
        nullable=True,
    )
    debito_automatico_ultimo: Mapped[date | None] = mapped_column(Date, nullable=True)
    debito_automatico_desde: Mapped[date | None] = mapped_column(Date, nullable=True)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    usuario: Mapped["Usuario"] = relationship("Usuario")
    billetera: Mapped["Billetera"] = relationship("Billetera", foreign_keys=[billetera_id])
    fechas_resumen: Mapped[list["FechaResumenTarjeta"]] = relationship(
        "FechaResumenTarjeta", back_populates="tarjeta", cascade="all, delete-orphan"
    )

    @property
    def proximo_vencimiento(self) -> date:
        from app.services import calendario_tarjeta_service
        from app.utils.fecha import hoy_argentina
        return calendario_tarjeta_service.vencimiento_proximo(self, hoy_argentina())

    @property
    def proximo_cierre(self) -> date:
        from app.services import calendario_tarjeta_service
        return calendario_tarjeta_service.cierre_de_vencimiento(self, self.proximo_vencimiento)

    @property
    def texto_fechas(self) -> str:
        from app.services import calendario_tarjeta_service
        return calendario_tarjeta_service.texto_fechas(self)

    def __repr__(self) -> str:
        return (
            "TarjetaCredito("
            f"id={self.id!r}, "
            f"nombre={self.nombre!r}, "
            f"red={self.red.value!r}, "
            f"moneda={self.moneda.value!r}"
            ")"
        )
