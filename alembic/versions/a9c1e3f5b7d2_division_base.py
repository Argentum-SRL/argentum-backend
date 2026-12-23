"""Crea las tablas de la división de gastos (7.14 D0).

Qué hace:
- Crea grupos_division, participantes_division, eventos_division, gastos_division,
  invitaciones_division, pases_division, items_gasto_division, pagadores_gasto_division,
  partes_gasto_division y consumos_item_division, con sus CHECK, índices y RLS.

Invariante de datos:
- No modifica ninguna tabla, columna ni fila existente: solo suma tablas vacías.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade c3e5a7b9d1f4`: borra las 10 tablas (moneda_enum queda: ya estaba).

Revision ID: a9c1e3f5b7d2
Revises: c3e5a7b9d1f4
Create Date: 2026-12-22 18:30:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a9c1e3f5b7d2"
down_revision: Union[str, Sequence[str], None] = "c3e5a7b9d1f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# De los padres a los hijos.
TABLAS = (
    "grupos_division",
    "participantes_division",
    "eventos_division",
    "gastos_division",
    "invitaciones_division",
    "pases_division",
    "items_gasto_division",
    "pagadores_gasto_division",
    "partes_gasto_division",
    "consumos_item_division",
)


def upgrade() -> None:
    """Crea las 10 tablas, vacías."""
    es_pg = op.get_bind().dialect.name == "postgresql"
    # moneda_enum ya existe
    moneda = (
        postgresql.ENUM("ARS", "USD", name="moneda_enum", create_type=False)
        if es_pg
        else sa.Enum("ARS", "USD", name="moneda_enum")
    )
    json = postgresql.JSONB() if es_pg else sa.JSON()

    op.create_table(
        "grupos_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("dueno_id", sa.UUID(), nullable=False),
        sa.Column("nombre", sa.String(length=80), nullable=False),
        sa.Column("moneda", moneda, nullable=False),
        sa.Column("estado", sa.String(length=10), server_default="activo", nullable=False),
        sa.Column("aprueba_dueno", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("fecha_archivado", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("estado IN ('activo', 'archivado')", name="ck_grupos_division_estado"),
        sa.CheckConstraint("version > 0", name="ck_grupos_division_version"),
        sa.ForeignKeyConstraint(["dueno_id"], ["usuarios.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_grupos_division_dueno_estado", "grupos_division", ["dueno_id", "estado"])

    op.create_table(
        "participantes_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grupo_id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=True),
        sa.Column("nombre", sa.String(length=120), nullable=False),
        sa.Column("clave_persona", sa.String(length=120), nullable=False),
        sa.Column("peso", sa.Numeric(6, 2), server_default="1", nullable=False),
        sa.Column("rol", sa.String(length=10), server_default="carga", nullable=False),
        sa.Column("es_pozo", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("alias_cobro", sa.String(length=60), nullable=True),
        sa.Column("activo", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "rol IN ('dueno', 'carga', 'mira')", name="ck_participantes_division_rol"
        ),
        sa.CheckConstraint("peso > 0", name="ck_participantes_division_peso"),
        sa.ForeignKeyConstraint(["grupo_id"], ["grupos_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_participantes_division_usuario_id", "participantes_division", ["usuario_id"]
    )
    op.create_index(
        "uq_participantes_division_persona",
        "participantes_division",
        ["grupo_id", "clave_persona"],
        unique=True,
    )
    op.create_index(
        "uq_participantes_division_pozo",
        "participantes_division",
        ["grupo_id"],
        unique=True,
        postgresql_where=sa.text("es_pozo"),
        sqlite_where=sa.text("es_pozo"),
    )
    op.create_index(
        "uq_participantes_division_usuario",
        "participantes_division",
        ["grupo_id", "usuario_id"],
        unique=True,
        postgresql_where=sa.text("usuario_id IS NOT NULL"),
        sqlite_where=sa.text("usuario_id IS NOT NULL"),
    )

    op.create_table(
        "eventos_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grupo_id", sa.UUID(), nullable=False),
        sa.Column("participante_id", sa.UUID(), nullable=True),
        sa.Column("tipo", sa.String(length=40), nullable=False),
        sa.Column("entidad", sa.String(length=20), nullable=False),
        sa.Column("entidad_id", sa.UUID(), nullable=True),
        sa.Column("antes", json, nullable=True),
        sa.Column("despues", json, nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["grupo_id"], ["grupos_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["participante_id"], ["participantes_division.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_eventos_division_grupo_fecha", "eventos_division", ["grupo_id", "fecha_creacion"]
    )

    op.create_table(
        "gastos_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grupo_id", sa.UUID(), nullable=False),
        sa.Column("descripcion", sa.String(length=120), nullable=False),
        sa.Column("categoria", sa.String(length=100), nullable=True),
        sa.Column("subcategoria", sa.String(length=100), nullable=True),
        sa.Column("fecha", sa.Date(), nullable=False),
        sa.Column("moneda", moneda, nullable=False),
        sa.Column("total", sa.Numeric(14, 2), nullable=False),
        sa.Column("modo", sa.String(length=12), nullable=False),
        sa.Column("turno", sa.Integer(), server_default="0", nullable=False),
        sa.Column("estado", sa.String(length=10), server_default="firme", nullable=False),
        sa.Column("cargado_por_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("borrado_en", sa.DateTime(timezone=True), nullable=True),
        sa.Column("borrado_por_id", sa.UUID(), nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "estado IN ('firme', 'en_duda', 'pendiente')", name="ck_gastos_division_estado"
        ),
        sa.CheckConstraint(
            "modo IN ('iguales', 'partes', 'porcentaje', 'montos', 'items')",
            name="ck_gastos_division_modo",
        ),
        sa.CheckConstraint("total > 0", name="ck_gastos_division_total"),
        sa.CheckConstraint("turno >= 0", name="ck_gastos_division_turno"),
        sa.CheckConstraint("version > 0", name="ck_gastos_division_version"),
        sa.ForeignKeyConstraint(["borrado_por_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["cargado_por_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["grupo_id"], ["grupos_division.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_gastos_division_grupo_fecha", "gastos_division", ["grupo_id", "fecha"])

    op.create_table(
        "invitaciones_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grupo_id", sa.UUID(), nullable=False),
        sa.Column("token_hmac", sa.String(length=64), nullable=False),
        sa.Column("rol", sa.String(length=10), nullable=False),
        sa.Column("vence_en", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revocada_en", sa.DateTime(timezone=True), nullable=True),
        sa.Column("usos", sa.Integer(), server_default="0", nullable=False),
        sa.Column("creada_por_id", sa.UUID(), nullable=False),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("rol IN ('carga', 'mira')", name="ck_invitaciones_division_rol"),
        sa.CheckConstraint("usos >= 0", name="ck_invitaciones_division_usos"),
        sa.ForeignKeyConstraint(["creada_por_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["grupo_id"], ["grupos_division.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_invitaciones_division_grupo_id", "invitaciones_division", ["grupo_id"])
    op.create_index(
        "uq_invitaciones_division_token", "invitaciones_division", ["token_hmac"], unique=True
    )

    op.create_table(
        "pases_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grupo_id", sa.UUID(), nullable=False),
        sa.Column("de_id", sa.UUID(), nullable=False),
        sa.Column("a_id", sa.UUID(), nullable=False),
        sa.Column("monto", sa.Numeric(14, 2), nullable=False),
        sa.Column("moneda", moneda, nullable=False),
        sa.Column("fecha", sa.Date(), nullable=False),
        sa.Column("estado", sa.String(length=12), server_default="avisado", nullable=False),
        sa.Column("cargado_por_id", sa.UUID(), nullable=False),
        sa.Column("borrado_en", sa.DateTime(timezone=True), nullable=True),
        sa.Column("borrado_por_id", sa.UUID(), nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "estado IN ('avisado', 'confirmado', 'rechazado')", name="ck_pases_division_estado"
        ),
        sa.CheckConstraint("de_id <> a_id", name="ck_pases_division_distintos"),
        sa.CheckConstraint("monto > 0", name="ck_pases_division_monto"),
        sa.ForeignKeyConstraint(["a_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["borrado_por_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["cargado_por_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["de_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["grupo_id"], ["grupos_division.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_pases_division_grupo_fecha", "pases_division", ["grupo_id", "fecha"])

    op.create_table(
        "items_gasto_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("gasto_id", sa.UUID(), nullable=False),
        sa.Column("orden", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tipo", sa.String(length=10), nullable=False),
        sa.Column("descripcion", sa.String(length=120), nullable=True),
        sa.Column("monto", sa.Numeric(14, 2), nullable=False),
        sa.Column("forma", sa.String(length=12), nullable=False),
        sa.CheckConstraint(
            "(tipo = 'consumo') = (forma = 'consumo')", name="ck_items_gasto_division_tipo_forma"
        ),
        sa.CheckConstraint(
            "forma IN ('consumo', 'iguales', 'proporcional')", name="ck_items_gasto_division_forma"
        ),
        sa.CheckConstraint(
            "tipo IN ('consumo', 'propina', 'cubierto', 'envio', 'otro')",
            name="ck_items_gasto_division_tipo",
        ),
        sa.CheckConstraint("monto > 0", name="ck_items_gasto_division_monto"),
        sa.ForeignKeyConstraint(["gasto_id"], ["gastos_division.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_items_gasto_division_gasto_orden", "items_gasto_division", ["gasto_id", "orden"]
    )

    op.create_table(
        "pagadores_gasto_division",
        sa.Column("gasto_id", sa.UUID(), nullable=False),
        sa.Column("participante_id", sa.UUID(), nullable=False),
        sa.Column("monto", sa.Numeric(14, 2), nullable=False),
        sa.CheckConstraint("monto > 0", name="ck_pagadores_gasto_division_monto"),
        sa.ForeignKeyConstraint(["gasto_id"], ["gastos_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["participante_id"], ["participantes_division.id"]),
        sa.PrimaryKeyConstraint("gasto_id", "participante_id"),
    )
    op.create_index(
        "ix_pagadores_gasto_division_participante_id",
        "pagadores_gasto_division",
        ["participante_id"],
    )

    op.create_table(
        "partes_gasto_division",
        sa.Column("gasto_id", sa.UUID(), nullable=False),
        sa.Column("participante_id", sa.UUID(), nullable=False),
        sa.Column("peso", sa.Numeric(6, 2), server_default="1", nullable=False),
        sa.Column("valor", sa.Numeric(14, 2), nullable=True),
        sa.Column("no_paga", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("monto", sa.Numeric(14, 2), nullable=False),
        sa.CheckConstraint("monto >= 0", name="ck_partes_gasto_division_monto"),
        sa.ForeignKeyConstraint(["gasto_id"], ["gastos_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["participante_id"], ["participantes_division.id"]),
        sa.PrimaryKeyConstraint("gasto_id", "participante_id"),
    )
    op.create_index(
        "ix_partes_gasto_division_participante_id", "partes_gasto_division", ["participante_id"]
    )

    op.create_table(
        "consumos_item_division",
        sa.Column("item_id", sa.UUID(), nullable=False),
        sa.Column("participante_id", sa.UUID(), nullable=False),
        sa.Column("peso", sa.Numeric(6, 2), server_default="1", nullable=False),
        sa.CheckConstraint("peso > 0", name="ck_consumos_item_division_peso"),
        sa.ForeignKeyConstraint(["item_id"], ["items_gasto_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["participante_id"], ["participantes_division.id"]),
        sa.PrimaryKeyConstraint("item_id", "participante_id"),
    )
    op.create_index(
        "ix_consumos_item_division_participante_id", "consumos_item_division", ["participante_id"]
    )

    if es_pg:
        for tabla in TABLAS:
            op.execute(f"ALTER TABLE public.{tabla} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Borra las 10 tablas con sus índices, de los hijos a los padres."""
    for tabla in reversed(TABLAS):
        op.drop_table(tabla)
