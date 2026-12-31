"""
División de gastos (bloque 7.14, paso D0, 22/12/2026).

Un grupo (viaje, casa, fútbol) junta los gastos que varias personas comparten. Las personas
del grupo pueden no tener cuenta de Argentum: alcanza con un nombre.

- grupos_division: el grupo, su dueño (siempre alguien con cuenta) y su moneda principal.
- participantes_division: quién está; con usuario_id si usa Argentum.
- gastos_division: cada gasto, con quién lo cargó, su estado (firme, en_duda si alguien dijo
  "esto no fue así", pendiente si el dueño los aprueba) y borrado que se puede deshacer.
- pagadores_gasto_division: quién puso la plata (puede ser más de una persona).
- items_gasto_division y consumos_item_division: el detalle por consumo y quién consumió qué;
  también propina, cubierto y envío.
- partes_gasto_division: lo que le toca a cada persona, ya calculado al centavo.
- pases_division: la plata que una persona le pasó a otra para saldar.
- invitaciones_division: links para sumarse (cargar o solo mirar); del link se guarda solo un
  resumen, nunca el link.
- eventos_division: el historial del grupo; no se edita ni se borra.

Los pases que faltan no se guardan: salen siempre del motor (app/services/division/pases.py).
Lo que cada persona anota en sus propias finanzas llega en D2, con sus vínculos.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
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
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.models.usuario import Moneda

# Valores que se guardan como texto (con su CHECK).
GRUPO_ACTIVO = "activo"
GRUPO_ARCHIVADO = "archivado"
GRUPO_BORRADO = "borrado"
ESTADOS_GRUPO = (GRUPO_ACTIVO, GRUPO_ARCHIVADO, GRUPO_BORRADO)

ROL_DUENO = "dueno"
ROL_CARGA = "carga"
ROL_MIRA = "mira"
ROLES_PARTICIPANTE = (ROL_DUENO, ROL_CARGA, ROL_MIRA)
ROLES_INVITACION = (ROL_CARGA, ROL_MIRA)

GASTO_FIRME = "firme"
GASTO_EN_DUDA = "en_duda"
GASTO_PENDIENTE = "pendiente"
ESTADOS_GASTO = (GASTO_FIRME, GASTO_EN_DUDA, GASTO_PENDIENTE)

# Un renglón es un consumo (de quienes lo consumieron) o un extra (de todos).
ITEM_CONSUMO = "consumo"
MODOS_GASTO = tuple(m.value for m in ModoReparto)
TIPOS_ITEM = (ITEM_CONSUMO, *(t.value for t in TipoExtra))
FORMAS_ITEM = (ITEM_CONSUMO, *(f.value for f in FormaExtra))

PASE_AVISADO = "avisado"
PASE_CONFIRMADO = "confirmado"
PASE_RECHAZADO = "rechazado"
ESTADOS_PASE = (PASE_AVISADO, PASE_CONFIRMADO, PASE_RECHAZADO)

PASE_NORMAL = "pase"
PASE_PERDON = "perdon"
TIPOS_PASE = (PASE_NORMAL, PASE_PERDON)

ANOTAR_SIEMPRE = "siempre"
ANOTAR_PREGUNTAR = "preguntar"
ANOTAR_NUNCA = "nunca"
OPCIONES_ANOTAR = (ANOTAR_SIEMPRE, ANOTAR_PREGUNTAR, ANOTAR_NUNCA)

# Quién puede tocar los gastos y pases de un grupo: todos, o quien los cargó y el dueño.
EDITAN_TODOS = "todos"
EDITAN_PROPIOS = "propios"
OPCIONES_EDITAN = (EDITAN_TODOS, EDITAN_PROPIOS)

# Quién resuelve un "esto no fue así": el dueño, o también quien cargó el gasto.
RESUELVEN_DUENO = "dueno"
RESUELVEN_PARTES = "partes"
OPCIONES_RESUELVEN = (RESUELVEN_DUENO, RESUELVEN_PARTES)

AVISOS_TODOS = "todos"
AVISOS_MIOS = "mios"
AVISOS_NUNCA = "nunca"
OPCIONES_AVISOS = (AVISOS_TODOS, AVISOS_MIOS, AVISOS_NUNCA)

ANOTACION_ANOTADO = "anotado"
ANOTACION_FALTA_PAGO = "falta_pago"
ANOTACION_SIN_CUENTA = "sin_cuenta"
ANOTACION_SOLO_DEUDA = "solo_deuda"
ANOTACION_POR_DECIDIR = "por_decidir"
ANOTACION_NO_ANOTADO = "no_anotado"
ESTADOS_ANOTACION = (
    ANOTACION_ANOTADO,
    ANOTACION_FALTA_PAGO,
    ANOTACION_SIN_CUENTA,
    ANOTACION_SOLO_DEUDA,
    ANOTACION_POR_DECIDIR,
    ANOTACION_NO_ANOTADO,
)


def _en(columna: str, valores: tuple[str, ...]) -> str:
    """Condición SQL "columna IN ('a', 'b')" para los CHECK."""
    return f"{columna} IN ({', '.join(repr(v) for v in valores)})"


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _moneda() -> SAEnum:
    return SAEnum(Moneda, values_callable=lambda obj: [e.value for e in obj], name="moneda_enum")


def _fk(destino: str, borrado: str | None = None) -> ForeignKey:
    return ForeignKey(destino, ondelete=borrado)


class GrupoDivision(Base):
    __tablename__ = "grupos_division"
    __table_args__ = (
        CheckConstraint(_en("estado", ESTADOS_GRUPO), name="ck_grupos_division_estado"),
        CheckConstraint("version > 0", name="ck_grupos_division_version"),
        CheckConstraint(_en("editan", OPCIONES_EDITAN), name="ck_grupos_division_editan"),
        CheckConstraint(_en("resuelven", OPCIONES_RESUELVEN), name="ck_grupos_division_resuelven"),
        Index("ix_grupos_division_dueno_estado", "dueno_id", "estado"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    dueno_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("usuarios.id"), nullable=False
    )
    nombre: Mapped[str] = mapped_column(String(80), nullable=False)
    moneda: Mapped[Moneda] = mapped_column(_moneda(), nullable=False)
    estado: Mapped[str] = mapped_column(
        String(10), nullable=False, default=GRUPO_ACTIVO, server_default=GRUPO_ACTIVO
    )
    # Los gastos nuevos los aprueba el dueño (decisión DT-2: opcional, apagado).
    aprueba_dueno: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    editan: Mapped[str] = mapped_column(
        String(10), nullable=False, default=EDITAN_TODOS, server_default=EDITAN_TODOS
    )
    resuelven: Mapped[str] = mapped_column(
        String(10), nullable=False, default=RESUELVEN_DUENO, server_default=RESUELVEN_DUENO
    )
    # Sube con cada cambio: quien guarda sobre una versión vieja se entera.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    fecha_archivado: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    fecha_borrado: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class ParticipanteDivision(Base):
    __tablename__ = "participantes_division"
    __table_args__ = (
        CheckConstraint("peso > 0", name="ck_participantes_division_peso"),
        CheckConstraint(_en("rol", ROLES_PARTICIPANTE), name="ck_participantes_division_rol"),
        CheckConstraint(_en("anotar", OPCIONES_ANOTAR), name="ck_participantes_division_anotar"),
        CheckConstraint(_en("avisos", OPCIONES_AVISOS), name="ck_participantes_division_avisos"),
        # Nadie está dos veces en un grupo: ni por nombre ni por cuenta de Argentum.
        Index(
            "uq_participantes_division_persona", "grupo_id", "clave_persona", unique=True
        ),
        Index(
            "uq_participantes_division_usuario",
            "grupo_id",
            "usuario_id",
            unique=True,
            postgresql_where=text("usuario_id IS NOT NULL"),
            sqlite_where=text("usuario_id IS NOT NULL"),
        ),
        # Un solo pozo por grupo.
        Index(
            "uq_participantes_division_pozo",
            "grupo_id",
            unique=True,
            postgresql_where=text("es_pozo"),
            sqlite_where=text("es_pozo"),
        ),
        Index("ix_participantes_division_usuario_id", "usuario_id"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    grupo_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("grupos_division.id", "CASCADE"), nullable=False
    )
    usuario_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("usuarios.id", "SET NULL"), nullable=True
    )
    nombre: Mapped[str] = mapped_column(String(120), nullable=False)
    # Nombre normalizado (app/utils/nombres.clave_de_persona), la misma clave que las deudas.
    clave_persona: Mapped[str] = mapped_column(String(120), nullable=False)
    # Cuánto cuenta en las partes iguales: 1 una persona, 2 una pareja, 0,5 un chico.
    peso: Mapped[Decimal] = mapped_column(
        Numeric(6, 2), nullable=False, default=Decimal("1"), server_default="1"
    )
    rol: Mapped[str] = mapped_column(
        String(10), nullable=False, default=ROL_CARGA, server_default=ROL_CARGA
    )
    es_pozo: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Alias para que le pasen la plata (lo carga la propia persona, si quiere).
    alias_cobro: Mapped[str | None] = mapped_column(String(60), nullable=True)
    # Preferencia para anotar lo del grupo en sus cuentas: siempre, preguntar o nunca.
    anotar: Mapped[str] = mapped_column(
        String(10), nullable=False, default=ANOTAR_SIEMPRE, server_default=ANOTAR_SIEMPRE
    )
    # Preferencia de avisos del grupo: todos, mios o nunca.
    avisos: Mapped[str] = mapped_column(
        String(10), nullable=False, default=AVISOS_TODOS, server_default=AVISOS_TODOS
    )
    # Falso si se fue del grupo: sus gastos anteriores siguen contando.
    activo: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class GastoDivision(Base):
    __tablename__ = "gastos_division"
    __table_args__ = (
        CheckConstraint("total > 0", name="ck_gastos_division_total"),
        CheckConstraint(_en("modo", MODOS_GASTO), name="ck_gastos_division_modo"),
        CheckConstraint(_en("estado", ESTADOS_GASTO), name="ck_gastos_division_estado"),
        CheckConstraint("turno >= 0", name="ck_gastos_division_turno"),
        CheckConstraint("version > 0", name="ck_gastos_division_version"),
        CheckConstraint(
            "(reintegro_monto IS NULL AND reintegro_participante_id IS NULL) OR "
            "(reintegro_monto IS NOT NULL AND reintegro_participante_id IS NOT NULL "
            "AND reintegro_monto > 0 AND reintegro_monto <= total + COALESCE(ajuste_monto, 0))",
            name="ck_gastos_division_reintegro",
        ),
        CheckConstraint(
            "(ajuste_monto IS NULL AND ajuste_participante_id IS NULL "
            "AND ajuste_compartido IS NULL) OR "
            "(ajuste_monto IS NOT NULL AND ajuste_participante_id IS NOT NULL "
            "AND ajuste_compartido IS NOT NULL AND ajuste_monto <> 0 "
            "AND total + ajuste_monto > 0)",
            name="ck_gastos_division_ajuste",
        ),
        CheckConstraint(
            "((estado = 'en_duda') = (duda_por_id IS NOT NULL)) "
            "AND (duda_por_id IS NOT NULL OR duda_motivo IS NULL)",
            name="ck_gastos_division_duda",
        ),
        Index("ix_gastos_division_grupo_fecha", "grupo_id", "fecha"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    grupo_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("grupos_division.id", "CASCADE"), nullable=False
    )
    descripcion: Mapped[str] = mapped_column(String(120), nullable=False)
    # Categoría y subcategoría sugeridas, por nombre del catálogo: cada persona usa la suya.
    categoria: Mapped[str | None] = mapped_column(String(100), nullable=True)
    subcategoria: Mapped[str | None] = mapped_column(String(100), nullable=True)
    fecha: Mapped[date] = mapped_column(Date, nullable=False)
    moneda: Mapped[Moneda] = mapped_column(_moneda(), nullable=False)
    # Todo lo que se pagó, con propina, cubierto y envío.
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    modo: Mapped[str] = mapped_column(String(12), nullable=False)
    # A quién le tocan los centavos que sobran (rota de un gasto a otro).
    turno: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    estado: Mapped[str] = mapped_column(
        String(10), nullable=False, default=GASTO_FIRME, server_default=GASTO_FIRME
    )
    cargado_por_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # Borrado que se puede deshacer: queda tachado con quién y cuándo.
    borrado_en: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    borrado_por_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=True
    )
    # Reintegro repartido entre todos y quién lo recibió (7.14 D2).
    reintegro_monto: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    reintegro_participante_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "participantes_division.id", name="fk_gastos_division_reintegro_participante_id"
        ),
        nullable=True,
    )
    # Descuento (< 0) o recargo (> 0) de quien pagó, opcionalmente compartido (7.14 D2).
    ajuste_monto: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    ajuste_participante_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "participantes_division.id", name="fk_gastos_division_ajuste_participante_id"
        ),
        nullable=True,
    )
    ajuste_compartido: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Quién dijo "esto no fue así" y el motivo opcional (7.14 D3).
    duda_por_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("participantes_division.id", name="fk_gastos_division_duda_por_id"),
        nullable=True,
    )
    duda_motivo: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Alguien que no es el dueño cambió la plata y el dueño todavía no aprobó esa versión.
    falta_aprobar: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class PagadorGastoDivision(Base):
    __tablename__ = "pagadores_gasto_division"
    __table_args__ = (
        CheckConstraint("monto > 0", name="ck_pagadores_gasto_division_monto"),
        Index("ix_pagadores_gasto_division_participante_id", "participante_id"),
    )

    gasto_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("gastos_division.id", "CASCADE"), primary_key=True
    )
    participante_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), primary_key=True
    )
    monto: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)


class ItemGastoDivision(Base):
    __tablename__ = "items_gasto_division"
    __table_args__ = (
        CheckConstraint("monto > 0", name="ck_items_gasto_division_monto"),
        CheckConstraint(_en("tipo", TIPOS_ITEM), name="ck_items_gasto_division_tipo"),
        CheckConstraint(_en("forma", FORMAS_ITEM), name="ck_items_gasto_division_forma"),
        # Un consumo se reparte entre quienes lo consumieron; lo demás, entre todos.
        CheckConstraint(
            "(tipo = 'consumo') = (forma = 'consumo')", name="ck_items_gasto_division_tipo_forma"
        ),
        CheckConstraint(
            "unidades IS NULL OR (unidades BETWEEN 1 AND 999)",
            name="ck_items_gasto_division_unidades",
        ),
        Index("ix_items_gasto_division_gasto_orden", "gasto_id", "orden"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    gasto_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("gastos_division.id", "CASCADE"), nullable=False
    )
    orden: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tipo: Mapped[str] = mapped_column(String(10), nullable=False)
    descripcion: Mapped[str | None] = mapped_column(String(120), nullable=True)
    monto: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    forma: Mapped[str] = mapped_column(String(12), nullable=False)
    # Cantidad de unidades del consumo (opcional): cada persona marca cuántas tomó.
    unidades: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ConsumoItemDivision(Base):
    __tablename__ = "consumos_item_division"
    __table_args__ = (
        CheckConstraint("peso > 0", name="ck_consumos_item_division_peso"),
        Index("ix_consumos_item_division_participante_id", "participante_id"),
    )

    item_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("items_gasto_division.id", "CASCADE"), primary_key=True
    )
    participante_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), primary_key=True
    )
    peso: Mapped[Decimal] = mapped_column(
        Numeric(6, 2), nullable=False, default=Decimal("1"), server_default="1"
    )


class ParteGastoDivision(Base):
    __tablename__ = "partes_gasto_division"
    __table_args__ = (
        CheckConstraint("monto >= 0", name="ck_partes_gasto_division_monto"),
        CheckConstraint("monto + ajuste >= 0", name="ck_partes_gasto_division_ajuste"),
        CheckConstraint(
            "reintegro >= 0 AND reintegro <= monto + ajuste",
            name="ck_partes_gasto_division_reintegro",
        ),
        Index("ix_partes_gasto_division_participante_id", "participante_id"),
    )

    gasto_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("gastos_division.id", "CASCADE"), primary_key=True
    )
    participante_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), primary_key=True
    )
    # Cuánto contó en este gasto (el peso de la persona ese día).
    peso: Mapped[Decimal] = mapped_column(
        Numeric(6, 2), nullable=False, default=Decimal("1"), server_default="1"
    )
    # Lo que se cargó según el modo: ajuste, partes, porcentaje o monto (vacío si nada).
    valor: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    # Invitado a este gasto (el cumpleañero): su parte la ponen los demás.
    no_paga: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Lo que le toca, calculado por el motor. La suma da el total del gasto.
    monto: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    # Lo que le toca de un reintegro repartido (7.14 D2): se resta de monto en los saldos.
    reintegro: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0"), server_default="0"
    )
    # Lo que le toca de un descuento (< 0) o recargo (> 0) compartido (7.14 D2).
    ajuste: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0"), server_default="0"
    )
    # Paga lo que nadie marcó en un gasto por consumo. Si nadie lo tiene, va entre todos.
    sin_marcar: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


class PaseDivision(Base):
    __tablename__ = "pases_division"
    __table_args__ = (
        CheckConstraint("monto > 0", name="ck_pases_division_monto"),
        CheckConstraint("de_id <> a_id", name="ck_pases_division_distintos"),
        CheckConstraint(_en("estado", ESTADOS_PASE), name="ck_pases_division_estado"),
        CheckConstraint(_en("tipo", TIPOS_PASE), name="ck_pases_division_tipo"),
        Index("ix_pases_division_grupo_fecha", "grupo_id", "fecha"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    grupo_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("grupos_division.id", "CASCADE"), nullable=False
    )
    de_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=False
    )
    a_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=False
    )
    monto: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    moneda: Mapped[Moneda] = mapped_column(_moneda(), nullable=False)
    fecha: Mapped[date] = mapped_column(Date, nullable=False)
    # "Le pasé" queda avisado hasta que quien recibe lo confirma o lo rechaza.
    estado: Mapped[str] = mapped_column(
        String(12), nullable=False, default=PASE_AVISADO, server_default=PASE_AVISADO
    )
    # 'pase' si se pasaron plata; 'perdon' si se dejó así una deuda dentro del grupo.
    tipo: Mapped[str] = mapped_column(
        String(10), nullable=False, default=PASE_NORMAL, server_default=PASE_NORMAL
    )
    cargado_por_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=False
    )
    borrado_en: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    borrado_por_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=True
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class InvitacionDivision(Base):
    __tablename__ = "invitaciones_division"
    __table_args__ = (
        CheckConstraint(_en("rol", ROLES_INVITACION), name="ck_invitaciones_division_rol"),
        CheckConstraint("usos >= 0", name="ck_invitaciones_division_usos"),
        Index("uq_invitaciones_division_token", "token_hmac", unique=True),
        Index("ix_invitaciones_division_grupo_id", "grupo_id"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    grupo_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("grupos_division.id", "CASCADE"), nullable=False
    )
    # Resumen HMAC-SHA256 del link (app/core/claves.py). El link no se guarda.
    token_hmac: Mapped[str] = mapped_column(String(64), nullable=False)
    rol: Mapped[str] = mapped_column(String(10), nullable=False)
    vence_en: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revocada_en: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    usos: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    creada_por_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=False
    )
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class EventoDivision(Base):
    __tablename__ = "eventos_division"
    __table_args__ = (
        Index("ix_eventos_division_grupo_fecha", "grupo_id", "fecha_creacion"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    grupo_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("grupos_division.id", "CASCADE"), nullable=False
    )
    # Quién lo hizo (vacío si lo hizo la app).
    participante_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=True
    )
    # Qué pasó ("gasto_cargado", "gasto_cambiado"...) y sobre qué.
    tipo: Mapped[str] = mapped_column(String(40), nullable=False)
    entidad: Mapped[str] = mapped_column(String(20), nullable=False)
    entidad_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    antes: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    despues: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class AnotacionDivision(Base):
    """Vínculo entre un gasto o pase del grupo y lo anotado en las finanzas de una persona."""

    __tablename__ = "anotaciones_division"
    __table_args__ = (
        CheckConstraint(
            "(gasto_id IS NOT NULL AND pase_id IS NULL) OR "
            "(gasto_id IS NULL AND pase_id IS NOT NULL)",
            name="ck_anotaciones_division_origen",
        ),
        CheckConstraint(_en("estado", ESTADOS_ANOTACION), name="ck_anotaciones_division_estado"),
        CheckConstraint("medio >= 0", name="ck_anotaciones_division_medio"),
        Index(
            "uq_anotaciones_division_gasto_participante",
            "gasto_id",
            "participante_id",
            "usuario_id",
            "medio",
            unique=True,
            postgresql_where=text("gasto_id IS NOT NULL"),
            sqlite_where=text("gasto_id IS NOT NULL"),
        ),
        Index(
            "uq_anotaciones_division_pase_participante",
            "pase_id",
            "participante_id",
            "usuario_id",
            unique=True,
            postgresql_where=text("pase_id IS NOT NULL"),
            sqlite_where=text("pase_id IS NOT NULL"),
        ),
        Index("ix_anotaciones_division_grupo_id", "grupo_id"),
        Index("ix_anotaciones_division_usuario_id", "usuario_id"),
        Index(
            "ix_anotaciones_division_transaccion_id",
            "transaccion_id",
            postgresql_where=text("transaccion_id IS NOT NULL"),
            sqlite_where=text("transaccion_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    grupo_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("grupos_division.id", "CASCADE"), nullable=False
    )
    participante_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=False
    )
    usuario_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("usuarios.id"), nullable=False
    )
    gasto_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("gastos_division.id", "CASCADE"), nullable=True
    )
    pase_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("pases_division.id", "CASCADE"), nullable=True
    )
    transaccion_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("transacciones.id", "SET NULL"), nullable=True
    )
    transaccion_creada: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    movimiento_deuda_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("movimientos_deuda.id", "SET NULL"), nullable=True
    )
    cuenta_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("billeteras.id", "SET NULL"), nullable=True
    )
    estado: Mapped[str] = mapped_column(String(12), nullable=False)
    # True: se anota; False: solo la deuda; NULL: falta decidir.
    anotar: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=True, server_default=text("true")
    )
    # Orden del medio de pago en un gasto (0 para el primero o único, 1..4 para los demás).
    medio: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Si es True, lo anotado queda congelado y no vuelve a sincronizarse (7.14 D3).
    congelada: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    datos_pago: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class SesionInvitadoDivision(Base):
    """Sesión temporal de una persona invitada por link (sin cuenta de Argentum)."""

    __tablename__ = "sesiones_invitado_division"
    __table_args__ = (
        CheckConstraint(_en("rol", ROLES_INVITACION), name="ck_sesiones_invitado_division_rol"),
        CheckConstraint(
            "rol <> 'carga' OR participante_id IS NOT NULL",
            name="ck_sesiones_invitado_division_participante",
        ),
        Index("uq_sesiones_invitado_division_token", "token_hmac", unique=True),
        Index("ix_sesiones_invitado_division_grupo_id", "grupo_id"),
        Index("ix_sesiones_invitado_division_participante_id", "participante_id"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    grupo_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("grupos_division.id", "CASCADE"), nullable=False
    )
    invitacion_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("invitaciones_division.id", "CASCADE"), nullable=False
    )
    participante_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), _fk("participantes_division.id"), nullable=True
    )
    token_hmac: Mapped[str] = mapped_column(String(64), nullable=False)
    rol: Mapped[str] = mapped_column(String(10), nullable=False)
    vence_en: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cerrada_en: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )


class ClaveInvitadoDivision(Base):
    """Claves de idempotencia propias de cada sesión de invitado en división."""

    __tablename__ = "claves_invitado_division"
    __table_args__ = (
        Index("uq_claves_invitado_division_sesion_clave", "sesion_id", "clave", unique=True),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    sesion_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), _fk("sesiones_invitado_division.id", "CASCADE"), nullable=False
    )
    clave: Mapped[str] = mapped_column(String(100), nullable=False)
    hash_pedido: Mapped[str] = mapped_column(String(64), nullable=False)
    codigo_http: Mapped[int] = mapped_column(Integer, nullable=False)
    respuesta: Mapped[Any] = mapped_column(JSONB, nullable=False)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_ahora
    )
