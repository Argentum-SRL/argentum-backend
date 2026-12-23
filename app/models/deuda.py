"""
Deudas (bloque 7.1, paso T0, 16/12/2026).

Una deuda es algo que la persona debe (Debés) o que le deben (Te deben), con una persona o
una entidad (banco, billetera, financiera). Puede no estar atada a ninguna cuenta.

- deudas: la deuda en sí (con quién, en qué moneda, y si es un préstamo de banco o
  billetera, lo recibido, la cantidad de cuotas y la tasa estimada o deducida).
- movimientos_deuda: lo que la hace crecer (alta), bajar (pago) o cerrar (perdón). Cada
  movimiento puede tener transacciones vinculadas (transacciones.movimiento_deuda_id) con su
  rol: la parte de la deuda (pedido, devuelto, prestado, cobrado) no es gasto ni ingreso; el
  costo (interés, IVA y seguro) y el perdón sí lo son. Lo decide definiciones_service.

El saldo de cada deuda y todo número de deudas sale de un solo lugar:
app.services.deudas.resumen_deudas (P5 de la base de conocimiento).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.usuario import Moneda

if TYPE_CHECKING:
    from app.models.billetera import Billetera


class SentidoDeuda(str, Enum):
    """Para qué lado va la deuda."""

    DEBES = "debes"
    TE_DEBEN = "te_deben"


class TipoDeuda(str, Enum):
    """Qué clase de deuda es (decide cómo se estima el costo)."""

    PRESTAMO = "prestamo"  # banco, billetera o financiera, en cuotas
    PERSONA = "persona"  # familiar, amigo, conocido; sin interés
    ADELANTO_SUELDO = "adelanto_sueldo"  # un solo pago con el próximo cobro
    DESCUBIERTO = "descubierto"  # cuenta corriente en negativo


class EstadoDeuda(str, Enum):
    """Estado de la deuda."""

    ACTIVA = "activa"
    SALDADA = "saldada"
    PERDONADA = "perdonada"


class OrigenTasaDeuda(str, Enum):
    """De dónde sale la tasa de un préstamo (nunca la carga la persona, P2)."""

    ESTIMADA = "estimada"  # promedio del BCRA; se muestra "estimado"
    DEDUCIDA = "deducida"  # sale de la cuota real (primer débito o la que dijo la persona)
    SIN_COSTO = "sin_costo"  # la cuota real no tiene costo


class TipoMovimientoDeuda(str, Enum):
    """Qué le pasa a la deuda con el movimiento."""

    ALTA = "alta"  # nace o crece (recibiste, prestaste, gasto compartido)
    PAGO = "pago"  # baja (devolviste o te devolvieron), con su costo si tiene
    PERDON = "perdon"  # se perdona lo que falta


# Roles de una transacción vinculada a una deuda (transacciones.rol_deuda).
ROL_PEDIDO = "pedido"  # entra plata que te prestaron (Debés)
ROL_DEVUELTO = "devuelto"  # sale plata para devolver lo que debías (Debés)
ROL_PRESTADO = "prestado"  # sale plata que prestaste (Te deben)
ROL_COBRADO = "cobrado"  # entra plata que te devolvieron (Te deben)
ROL_COSTO = "costo"  # interés, IVA y seguro de una cuota: es gasto
ROL_PERDON = "perdon"  # lo perdonado: es gasto (o ingreso si te lo perdonan)

ROLES_CAPITAL = (ROL_PEDIDO, ROL_DEVUELTO, ROL_PRESTADO, ROL_COBRADO)
ROLES_RESULTADO = (ROL_COSTO, ROL_PERDON)
ROLES_DEUDA = ROLES_CAPITAL + ROLES_RESULTADO


def _enum(tipo: type[Enum], nombre: str) -> SAEnum:
    """Enum de SQLAlchemy guardado por valor (igual que el resto de los modelos)."""
    return SAEnum(tipo, values_callable=lambda obj: [e.value for e in obj], name=nombre)


class Deuda(Base):
    __tablename__ = "deudas"
    __table_args__ = (
        CheckConstraint(
            "sentido = 'debes' OR tipo = 'persona'", name="ck_deudas_te_deben_solo_persona"
        ),
        CheckConstraint("capital IS NULL OR capital > 0", name="ck_deudas_capital_positivo"),
        CheckConstraint(
            "cantidad_cuotas IS NULL OR cantidad_cuotas > 0", name="ck_deudas_cuotas_positivas"
        ),
        CheckConstraint("tna IS NULL OR tna >= 0", name="ck_deudas_tna_no_negativa"),
        CheckConstraint(
            "cuota_informada IS NULL OR cuota_informada > 0",
            name="ck_deudas_cuota_informada_positiva",
        ),
        Index("ix_deudas_usuario_estado", "usuario_id", "estado"),
        # Un solo saldo por persona: una sola deuda activa por persona, lado y moneda.
        Index(
            "uq_deudas_persona_activa",
            "usuario_id",
            "sentido",
            "moneda",
            "clave_persona",
            unique=True,
            postgresql_where=text("tipo = 'persona' AND estado = 'activa'"),
            sqlite_where=text("tipo = 'persona' AND estado = 'activa'"),
        ),
        # Un solo descubierto activo por billetera (T3).
        Index(
            "uq_deudas_descubierto_activo",
            "billetera_id",
            unique=True,
            postgresql_where=text("tipo = 'descubierto' AND estado = 'activa'"),
            sqlite_where=text("tipo = 'descubierto' AND estado = 'activa'"),
        ),
        # Una sola deuda por grupo de división y moneda para cada persona (7.14 D2).
        Index(
            "uq_deudas_grupo_division",
            "usuario_id",
            "grupo_division_id",
            "moneda",
            unique=True,
            postgresql_where=text("grupo_division_id IS NOT NULL"),
            sqlite_where=text("grupo_division_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("usuarios.id"), nullable=False
    )
    sentido: Mapped[SentidoDeuda] = mapped_column(
        _enum(SentidoDeuda, "sentido_deuda_enum"), nullable=False
    )
    tipo: Mapped[TipoDeuda] = mapped_column(_enum(TipoDeuda, "tipo_deuda_enum"), nullable=False)
    estado: Mapped[EstadoDeuda] = mapped_column(
        _enum(EstadoDeuda, "estado_deuda_enum"),
        nullable=False,
        default=EstadoDeuda.ACTIVA,
        server_default=EstadoDeuda.ACTIVA.value,
    )
    # Cómo la llama la persona: "mi viejo", "Juan", "Banco Nación", "Mercado Pago".
    nombre: Mapped[str] = mapped_column(String(120), nullable=False)
    # Nombre normalizado para juntar todo lo de una misma persona (solo tipo persona).
    clave_persona: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # Entidad del catálogo (app/core/entidades.py) si es un banco o billetera conocido.
    entidad_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    moneda: Mapped[Moneda] = mapped_column(_enum(Moneda, "moneda_enum"), nullable=False)
    # Cuenta donde entró la plata y de donde sale la cuota (puede no haber).
    billetera_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("billeteras.id", ondelete="SET NULL"), nullable=True
    )
    # Grupo de división de gastos al que pertenece este saldo (7.14 D2).
    grupo_division_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("grupos_division.id", ondelete="SET NULL", name="fk_deudas_grupo_division_id"),
        nullable=True,
    )
    # Préstamo y adelanto: lo recibido, la cantidad de cuotas y la tasa (TNA en %).
    capital: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    cantidad_cuotas: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tna: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    origen_tasa: Mapped[OrigenTasaDeuda | None] = mapped_column(
        _enum(OrigenTasaDeuda, "origen_tasa_deuda_enum"), nullable=True
    )
    # Cuota real (primer débito o la que dijo la persona); con ella se deduce la tasa.
    cuota_informada: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    fecha_primer_vencimiento: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Deuda con una persona: fecha en que quedaron en devolver (si la hay).
    fecha_acordada: Mapped[date | None] = mapped_column(Date, nullable=True)
    fecha_inicio: Mapped[date] = mapped_column(Date, nullable=False)
    fecha_cierre: Mapped[date | None] = mapped_column(Date, nullable=True)
    nota: Mapped[str | None] = mapped_column(String(300), nullable=True)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    billetera: Mapped["Billetera | None"] = relationship("Billetera")
    movimientos: Mapped[list["MovimientoDeuda"]] = relationship(
        "MovimientoDeuda", back_populates="deuda", order_by="MovimientoDeuda.fecha"
    )

    def __repr__(self) -> str:
        return (
            "Deuda("
            f"id={self.id!r}, "
            f"sentido={self.sentido.value!r}, "
            f"tipo={self.tipo.value!r}, "
            f"moneda={self.moneda.value!r}"
            ")"
        )


class MovimientoDeuda(Base):
    __tablename__ = "movimientos_deuda"
    __table_args__ = (
        CheckConstraint("monto_capital >= 0", name="ck_movimientos_deuda_capital_no_negativo"),
        CheckConstraint("monto_costo >= 0", name="ck_movimientos_deuda_costo_no_negativo"),
        CheckConstraint(
            "monto_capital > 0 OR monto_costo > 0", name="ck_movimientos_deuda_con_monto"
        ),
        CheckConstraint(
            "tipo = 'pago' OR monto_costo = 0", name="ck_movimientos_deuda_costo_solo_en_pago"
        ),
        CheckConstraint(
            "numero_cuota IS NULL OR numero_cuota > 0", name="ck_movimientos_deuda_numero_cuota"
        ),
        Index("ix_movimientos_deuda_deuda_fecha", "deuda_id", "fecha"),
        Index("ix_movimientos_deuda_usuario_id", "usuario_id"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    deuda_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("deudas.id"), nullable=False
    )
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("usuarios.id"), nullable=False
    )
    tipo: Mapped[TipoMovimientoDeuda] = mapped_column(
        _enum(TipoMovimientoDeuda, "tipo_movimiento_deuda_enum"), nullable=False
    )
    # Parte de la deuda que sube (alta) o baja (pago, perdón). Siempre positiva.
    monto_capital: Mapped[Decimal] = mapped_column(
        Numeric(15, 2), nullable=False, default=Decimal("0"), server_default="0"
    )
    # Costo de la cuota (interés + IVA + seguro). Solo en pagos.
    monto_costo: Mapped[Decimal] = mapped_column(
        Numeric(15, 2), nullable=False, default=Decimal("0"), server_default="0"
    )
    numero_cuota: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fecha: Mapped[date] = mapped_column(Date, nullable=False)
    nota: Mapped[str | None] = mapped_column(String(300), nullable=True)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    deuda: Mapped[Deuda] = relationship("Deuda", back_populates="movimientos")

    def __repr__(self) -> str:
        return (
            "MovimientoDeuda("
            f"id={self.id!r}, "
            f"deuda_id={self.deuda_id!r}, "
            f"tipo={self.tipo.value!r}, "
            f"monto_capital={self.monto_capital!r}, "
            f"fecha={self.fecha!r}"
            ")"
        )
