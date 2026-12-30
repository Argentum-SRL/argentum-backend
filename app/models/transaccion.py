from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from uuid import UUID, uuid4
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.usuario import Usuario
    from app.models.categoria import Categoria
    from app.models.subcategoria import Subcategoria
    from app.models.billetera import Billetera
    from app.models.importacion import ImportacionResumen
    from app.models.tarjeta_credito import TarjetaCredito
    from app.models.suscripcion import Suscripcion
    from app.models.movimiento_meta import MovimientoMeta

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, Enum as SAEnum, ForeignKey, Numeric, String, Index, text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.usuario import Moneda


class TipoTransaccion(str, Enum):
    INGRESO = "ingreso"
    EGRESO = "egreso"


class MetodoPago(str, Enum):
    EFECTIVO = "efectivo"
    DEBITO = "debito"
    TRANSFERENCIA = "transferencia"
    CREDITO = "credito"


class OrigenTransaccion(str, Enum):
    MANUAL = "manual"
    IA_WPP = "ia_wpp"
    IA_PDF = "ia_pdf"
    RECURRENTE = "recurrente"


class EstadoVerificacionTransaccion(str, Enum):
    CONFIRMADA = "confirmada"
    PENDIENTE = "pendiente"


class Transaccion(Base):
    """
    Modelo de transacciones de ingresos y egresos.

    REGLA DE CAMPOS DE TRAZABILIDAD MULTIMONEDA:
    Los campos `monto_original`, `moneda_original`, `cotizacion_aplicada` y `tipo_dolar_usado`
    se completan ÚNICAMENTE cuando existió una conversión de moneda en la transacción
    (por ejemplo, un gasto realizado en USD liquidado sobre una billetera en ARS, o viceversa).
    Si el movimiento se registró originalmente en la misma moneda de la billetera, estos campos
    permanecen estrictamente NULOS (None). Nunca se duplica información.

    DELIBERACIÓN DE LA ETAPA 2:
    En esta etapa de infraestructura, estos 4 campos quedan sin utilizar en la lógica de negocio.
    Su creación prepara el esquema de datos para la Etapa 3 en adelante, donde se introducirá
    la conversión automática. Ningún endpoint ni esquema Pydantic expone estos campos aún.
    """
    __tablename__ = "transacciones"
    __table_args__ = (
        Index("ix_transacciones_usuario_id", "usuario_id"),
        Index(
            "ix_transacciones_usuario_fecha_creacion",
            "usuario_id",
            text("fecha_creacion DESC"),
        ),
        Index("ix_transacciones_usuario_fecha", "usuario_id", "fecha"),
        Index("ix_transacciones_usuario_tipo_fecha", "usuario_id", "tipo", "fecha"),
        Index("ix_transacciones_billetera_id", "billetera_id"),
        Index("ix_transacciones_categoria_id", "categoria_id"),
        Index("ix_transacciones_subcategoria_id", "subcategoria_id"),
        Index("ix_transacciones_tarjeta_id", "tarjeta_id"),
        Index("ix_transacciones_estado_verificacion", "estado_verificacion"),
        Index("ix_transacciones_importacion_id", "importacion_id"),
        Index("idx_transacciones_import_hash", "usuario_id", "import_hash", unique=True, postgresql_where=text("import_hash IS NOT NULL")),
        Index("ix_transacciones_pago_resumen_vencimiento", "tarjeta_id", "pago_resumen_vencimiento", postgresql_where=text("pago_resumen_vencimiento IS NOT NULL")),
        Index("ix_transacciones_pago_origen_id", "pago_origen_id", postgresql_where=text("pago_origen_id IS NOT NULL")),
        Index("ix_transacciones_suscripcion_id", "suscripcion_id", postgresql_where=text("suscripcion_id IS NOT NULL")),
        Index("ix_transacciones_movimiento_meta_id", "movimiento_meta_id", postgresql_where=text("movimiento_meta_id IS NOT NULL")),
        Index("ix_transacciones_reintegro_de_id", "reintegro_de_id", postgresql_where=text("reintegro_de_id IS NOT NULL")),
        CheckConstraint(
            "(reintegro_de_id IS NULL AND tipo_espejo IS NULL) OR (reintegro_de_id IS NOT NULL AND tipo_espejo IN ('reintegro', 'parte'))",
            name="ck_transacciones_tipo_espejo",
        ),
        # Reintegro en resumen pagado (23/12/2026): recuerda en la compra el pago que ya lo descontó
        Index("ix_transacciones_reintegro_pago_id", "reintegro_pago_id", postgresql_where=text("reintegro_pago_id IS NOT NULL")),
        CheckConstraint(
            "reintegro_resumen IS NULL OR reintegro_resumen IN ('pagado', 'siguiente')",
            name="ck_transacciones_reintegro_resumen",
        ),
        # Deudas (7.1 T0): vínculo y rol van juntos; el rol de la parte de la deuda va con
        # su tipo (lo que entra es ingreso, lo que sale es egreso).
        Index("ix_transacciones_movimiento_deuda_id", "movimiento_deuda_id", postgresql_where=text("movimiento_deuda_id IS NOT NULL")),
        CheckConstraint(
            "(movimiento_deuda_id IS NULL AND rol_deuda IS NULL) OR (movimiento_deuda_id IS NOT NULL AND rol_deuda IS NOT NULL AND rol_deuda IN ('pedido', 'devuelto', 'prestado', 'cobrado', 'costo', 'perdon'))",
            name="ck_transacciones_rol_deuda",
        ),
        CheckConstraint(
            "rol_deuda IS NULL OR rol_deuda = 'perdon' OR (rol_deuda IN ('pedido', 'cobrado') AND tipo = 'ingreso') OR (rol_deuda IN ('devuelto', 'prestado', 'costo') AND tipo = 'egreso')",
            name="ck_transacciones_rol_deuda_tipo",
        ),
        # División de gastos (7.14 D2): vínculo a la anotación que creó o enganchó esta fila.
        Index(
            "ix_transacciones_anotacion_division_id",
            "anotacion_division_id",
            postgresql_where=text("anotacion_division_id IS NOT NULL"),
            sqlite_where=text("anotacion_division_id IS NOT NULL"),
        ),
        Index("ix_transacciones_presupuesto_id", "presupuesto_id", postgresql_where=text("presupuesto_id IS NOT NULL")),
        CheckConstraint(
            "NOT (excluir_presupuestos AND presupuesto_id IS NOT NULL)",
            name="ck_transacciones_presupuesto_exclusivo",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("usuarios.id"), nullable=False
    )
    tipo: Mapped[TipoTransaccion] = mapped_column(
        SAEnum(TipoTransaccion, values_callable=lambda obj: [e.value for e in obj], name="tipo_transaccion_enum"), nullable=False
    )
    monto: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    moneda: Mapped[Moneda] = mapped_column(SAEnum(Moneda, values_callable=lambda obj: [e.value for e in obj], name="moneda_enum"), nullable=False)
    fecha: Mapped[date] = mapped_column(Date, nullable=False)
    descripcion: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    categoria_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("categorias.id"), nullable=True
    )
    subcategoria_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("subcategorias.id"), nullable=True
    )
    metodo_pago: Mapped[MetodoPago | None] = mapped_column(
        SAEnum(MetodoPago, values_callable=lambda obj: [e.value for e in obj], name="metodo_pago_enum"), nullable=True
    )
    billetera_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("billeteras.id"), nullable=False
    )
    tarjeta_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("tarjetas_credito.id"), nullable=True
    )
    primer_vencimiento_manual: Mapped[date | None] = mapped_column(Date, nullable=True)
    es_cuota_hija: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # En cuotas > 1 se excluyen de gastos; en 1 pago computan como gasto de consumo.
    es_padre_cuotas: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    grupo_cuotas_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("grupos_cuotas.id"), nullable=True
    )
    origen: Mapped[OrigenTransaccion] = mapped_column(
        SAEnum(OrigenTransaccion, values_callable=lambda obj: [e.value for e in obj], name="origen_transaccion_enum"), nullable=False
    )
    estado_verificacion: Mapped[EstadoVerificacionTransaccion | None] = mapped_column(
        SAEnum(EstadoVerificacionTransaccion, values_callable=lambda obj: [e.value for e in obj], name="estado_verificacion_transaccion_enum"),
        nullable=True,
    )
    saldo_aplicado: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    import_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    importacion_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("importaciones_resumen.id"), nullable=True)
    titular_pdf: Mapped[str | None] = mapped_column(String(150), nullable=True)

    # Vínculo exacto de pago de resumen de tarjeta de crédito (Etapa 3A - Anti doble débito y Reversión)
    pago_resumen_vencimiento: Mapped[date | None] = mapped_column(Date, nullable=True)

    # Campos de trazabilidad de conversión multimoneda (Etapa 2 - Infraestructura)
    monto_original: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    moneda_original: Mapped[Moneda | None] = mapped_column(
        SAEnum(Moneda, values_callable=lambda obj: [e.value for e in obj], name="moneda_enum"), nullable=True
    )
    cotizacion_aplicada: Mapped[Decimal | None] = mapped_column(Numeric(15, 4), nullable=True)
    tipo_dolar_usado: Mapped[str | None] = mapped_column(String(30), nullable=True)

    # Vínculo a la transacción de pago que originó este egreso (ej. percepción impositiva) (Etapa 3C)
    pago_origen_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transacciones.id", ondelete="CASCADE"), nullable=True
    )

    # Vínculo a la suscripción que originó este egreso recurrente (Etapa Suscripciones)
    suscripcion_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("suscripciones.id", ondelete="SET NULL"), nullable=True
    )

    # Vínculo al movimiento de meta que originó esta transacción (Aportes/Retiros de metas)
    movimiento_meta_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("movimientos_meta.id", ondelete="SET NULL"), nullable=True
    )

    # Vínculo al movimiento de deuda (7.1 T0) y su rol: pedido, devuelto, prestado y cobrado
    # no son gasto ni ingreso; costo y perdon sí (lo decide definiciones_service).
    movimiento_deuda_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("movimientos_deuda.id"), nullable=True
    )
    rol_deuda: Mapped[str | None] = mapped_column(String(12), nullable=True)

    # Vínculo a la anotación de un grupo de división de gastos (7.14 D2).
    anotacion_division_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "anotaciones_division.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_transacciones_anotacion_division_id",
        ),
        nullable=True,
    )

    # Asignación manual o exclusión de presupuestos (híbrido: NULL + False = automático por categoría)
    presupuesto_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("presupuestos.id", ondelete="SET NULL"), nullable=True
    )
    excluir_presupuestos: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Campos de reintegro de compras (Fase 5C y Fase F1)
    reintegro_esperado: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    reintegro_de_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transacciones.id", ondelete="CASCADE"), nullable=True
    )
    tipo_espejo: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Vínculo en la compra con el pago de resumen que ya descontó su reintegro, dónde quedó y en qué vencimiento estaba
    reintegro_pago_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("transacciones.id", ondelete="SET NULL", name="fk_transacciones_reintegro_pago_id"),
        nullable=True,
    )
    reintegro_resumen: Mapped[str | None] = mapped_column(String(10), nullable=True)
    reintegro_vencimiento: Mapped[date | None] = mapped_column(Date, nullable=True)
    espejos_reintegro: Mapped[list[Transaccion]] = relationship(
        "Transaccion",
        foreign_keys="[Transaccion.reintegro_de_id]",
        passive_deletes=True,
        lazy="selectin",
    )

    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    usuario: Mapped[Usuario] = relationship("Usuario")
    categoria: Mapped[Categoria | None] = relationship("Categoria")
    subcategoria: Mapped[Subcategoria | None] = relationship("Subcategoria")
    billetera: Mapped[Billetera] = relationship("Billetera")
    tarjeta: Mapped[TarjetaCredito | None] = relationship("TarjetaCredito")
    importacion: Mapped[ImportacionResumen | None] = relationship("ImportacionResumen", back_populates="transacciones")
    suscripcion: Mapped[Suscripcion | None] = relationship("Suscripcion", back_populates="transacciones")
    movimiento_meta: Mapped[MovimientoMeta | None] = relationship("MovimientoMeta")

    @property
    def reintegro(self) -> dict | None:
        if getattr(self, "reintegro_de_id", None) is not None:
            return None
        espejos = getattr(self, "espejos_reintegro", None)
        if espejos:
            espejos_reintegro_puros = [
                e for e in espejos
                if getattr(e, "tipo_espejo", None) == "reintegro" and not getattr(e, "es_cuota_hija", False)
            ]
            if espejos_reintegro_puros:
                espejo = espejos_reintegro_puros[0]
                es_resumen = espejo.metodo_pago == MetodoPago.CREDITO
                otra_moneda = espejo.moneda != self.moneda
                monto_reintegro = (
                    self.reintegro_esperado
                    if otra_moneda and self.reintegro_esperado is not None
                    else abs(espejo.monto)
                )
                return {
                    "estado": "recibido",
                    "monto": monto_reintegro,
                    "fecha_recibido": espejo.fecha,
                    "destino": "resumen" if es_resumen else "cuenta",
                    "billetera_id": None if es_resumen else espejo.billetera_id,
                    "moneda": self.moneda,
                    "monto_pesos": abs(espejo.monto) if otra_moneda else None,
                }
        if getattr(self, "reintegro_esperado", None) is not None:
            return {
                "estado": "pendiente",
                "monto": self.reintegro_esperado,
                "fecha_recibido": None,
                "moneda": self.moneda,
                "monto_pesos": None,
            }
        return None

    def __repr__(self) -> str:
        return (
            "Transaccion("
            f"id={self.id!r}, "
            f"usuario_id={self.usuario_id!r}, "
            f"tipo={self.tipo.value!r}, "
            f"monto={self.monto!r}, "
            f"fecha={self.fecha!r}, "
            f"origen={self.origen.value!r}"
            ")"
        )
