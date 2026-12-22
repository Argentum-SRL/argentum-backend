from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.ajuste_saldo import AjusteSaldo
    from app.models.contenedor import Contenedor
    from app.models.rendimiento_billetera import RendimientoBilletera

from app.core.database import Base
from app.models.eventos_cuentas import resolver_contenedor_core
from app.models.usuario import Moneda, Usuario


class EstadoBilletera(str, Enum):
    ACTIVA = "activa"
    ARCHIVADA = "archivada"


class TipoCuenta(str, Enum):
    """Tipo operativo de la cuenta dentro de su contenedor."""

    DIA_A_DIA = "dia_a_dia"
    APARTADO = "apartado"
    INVERSION = "inversion"


class PropositoApartado(str, Enum):
    """Propósito de una cuenta de tipo apartado."""

    AHORRO = "ahorro"
    GASTOS_MES = "gastos_mes"


class ModalidadPlazoFijo(str, Enum):
    """Modalidad de una cuenta de plazo fijo."""

    TRADICIONAL = "tradicional"
    UVA = "uva"


class Billetera(Base):
    __tablename__ = "billeteras"
    __table_args__ = (
        Index("ix_billeteras_usuario_id", "usuario_id"),
        Index("ix_billeteras_estado", "estado"),
        Index("ix_billeteras_contenedor_id", "contenedor_id"),
        CheckConstraint(
            "es_inversion = (tipo_cuenta = 'inversion')",
            name="ck_billeteras_inversion_tipo",
        ),
        CheckConstraint(
            "(tipo_cuenta = 'apartado') = (proposito_apartado IS NOT NULL)",
            name="ck_billeteras_proposito_apartado",
        ),
        CheckConstraint(
            "pf_fecha_vencimiento IS NULL OR ("
            "tipo_cuenta = 'inversion' AND pf_monto IS NOT NULL AND "
            "pf_fecha_constitucion IS NOT NULL AND pf_modalidad IS NOT NULL AND "
            "pf_fecha_vencimiento > pf_fecha_constitucion)",
            name="ck_billeteras_plazo_fijo",
        ),
        CheckConstraint(
            "(pf_monto IS NULL AND pf_fecha_constitucion IS NULL AND "
            "pf_modalidad IS NULL) OR pf_fecha_vencimiento IS NOT NULL",
            name="ck_billeteras_plazo_fijo_campos",
        ),
        CheckConstraint(
            "descubierto IS NULL OR descubierto IN ('si', 'no', 'no_se')",
            name="ck_billeteras_descubierto",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("usuarios.id"), nullable=False
    )
    nombre: Mapped[str] = mapped_column(String(100), nullable=False)
    moneda: Mapped[Moneda] = mapped_column(
        SAEnum(Moneda, values_callable=lambda obj: [e.value for e in obj], name="moneda_enum"), nullable=False
    )
    saldo_actual: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False, default=Decimal("0"))
    saldo_inicial: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False, default=Decimal("0"))
    es_principal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    es_efectivo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    es_inversion: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    tna: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    entidad_id: Mapped[str | None] = mapped_column(String(50), nullable=True)

    @property
    def bank_id(self) -> str | None:
        return self.entidad_id

    @bank_id.setter
    def bank_id(self, value: str | None) -> None:
        self.entidad_id = value

    @property
    def entidad_efectiva(self) -> str | None:
        from app.core.entidades import entidad_de_billetera
        return entidad_de_billetera(self)

    @property
    def nombre_visible(self) -> str:
        """Devuelve el nombre jerárquico visible de la cuenta (D-1)."""
        from sqlalchemy.orm.exc import DetachedInstanceError
        from app.services.contenedores_service import (
            nombre_visible as _nombre_visible,
        )

        try:
            cont = self.contenedor
            if cont is None:
                return self.nombre
            cantidad = len(cont.cuentas)
        except DetachedInstanceError:
            return self.nombre
        return _nombre_visible(self.nombre, cont.nombre, cantidad)

    nivel_tasa: Mapped[str | None] = mapped_column(String(120), nullable=True)
    fecha_ultimo_rendimiento: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fecha_saldo: Mapped[date | None] = mapped_column(Date, nullable=True)
    tiene_punto_partida: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    fecha_ultimo_control: Mapped[date | None] = mapped_column(Date, nullable=True)
    # hasta qué día no se pregunta el saldo de esta billetera (Saltear)
    pregunta_saldo_pospuesta_hasta: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 7.1 T3: respuesta a "¿Tu banco te deja quedar en negativo?" ('si', 'no' o 'no_se').
    # Vacía mientras no contestó. La maneja app/services/deudas/descubierto.py.
    descubierto: Mapped[str | None] = mapped_column(String(6), nullable=True)

    @property
    def fecha_saldo_efectiva(self) -> date | None:
        from app.services.saldo_billetera_service import fecha_punto_partida
        return fecha_punto_partida(self)
    estado: Mapped[EstadoBilletera] = mapped_column(
        SAEnum(EstadoBilletera, values_callable=lambda obj: [e.value for e in obj], name="estado_billetera_enum"),
        nullable=False,
        default=EstadoBilletera.ACTIVA,
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    # Columnas de contenedor y clasificación de cuenta (fase_vc1_modelo)
    contenedor_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("contenedores.id", name="fk_billeteras_contenedor_id"),
        nullable=False,
        default=resolver_contenedor_core,
    )
    tipo_cuenta: Mapped[TipoCuenta] = mapped_column(
        SAEnum(
            TipoCuenta,
            values_callable=lambda obj: [e.value for e in obj],
            name="tipo_cuenta_enum",
        ),
        nullable=False,
        default=TipoCuenta.DIA_A_DIA,
        server_default="dia_a_dia",
    )
    proposito_apartado: Mapped[PropositoApartado | None] = mapped_column(
        SAEnum(
            PropositoApartado,
            values_callable=lambda obj: [e.value for e in obj],
            name="proposito_apartado_enum",
        ),
        nullable=True,
    )
    principal_de_moneda: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    orden_en_contenedor: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    tope_tasa: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    # Día en que la persona cargó o confirmó su tasa manual (VE): a los 30 días se le pregunta
    # si sigue siendo la misma. Sin tasa manual, None.
    fecha_tna: Mapped[date | None] = mapped_column(Date, nullable=True)
    pf_monto: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    pf_fecha_constitucion: Mapped[date | None] = mapped_column(Date, nullable=True)
    pf_fecha_vencimiento: Mapped[date | None] = mapped_column(Date, nullable=True)
    pf_modalidad: Mapped[ModalidadPlazoFijo | None] = mapped_column(
        SAEnum(
            ModalidadPlazoFijo,
            values_callable=lambda obj: [e.value for e in obj],
            name="modalidad_plazo_fijo_enum",
        ),
        nullable=True,
    )

    usuario: Mapped["Usuario"] = relationship("Usuario")
    contenedor: Mapped["Contenedor"] = relationship(
        "Contenedor", back_populates="cuentas"
    )
    rendimientos: Mapped[list["RendimientoBilletera"]] = relationship(
        "RendimientoBilletera", back_populates="billetera"
    )
    ajustes: Mapped[list["AjusteSaldo"]] = relationship(
        "AjusteSaldo", back_populates="billetera"
    )

    def __repr__(self) -> str:
        return (
            "Billetera("
            f"id={self.id!r}, "
            f"usuario_id={self.usuario_id!r}, "
            f"nombre={self.nombre!r}, "
            f"moneda={self.moneda.value!r}, "
            f"estado={self.estado.value!r}"
            ")"
        )
