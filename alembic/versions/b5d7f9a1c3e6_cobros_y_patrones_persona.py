"""Agrega usuarios.mes_modo y las tablas cobros_persona y patrones_persona (S2).

Qué hace:
- Agrega a usuarios la columna mes_modo (texto de hasta 10 caracteres, NOT NULL, por defecto
  'fijo') con el CHECK ck_usuarios_mes_modo ('fijo' o 'cobro').
- Crea la tabla cobros_persona para guardar los cobros declarados o ajustados por cada persona,
  con sus CHECKs, índice por usuario_id, índice único parcial uq_cobros_persona_arranca_mes
  (un solo arranca_mes activo por persona) y RLS en PostgreSQL.
- Crea la tabla patrones_persona para guardar lo aprendido por tema y clave (rehacible desde
  los movimientos), con unicidad (usuario_id, tema, clave) y RLS en PostgreSQL.

Invariante de datos:
- No modifica ningún saldo, ninguna transacción ni ninguna columna existente. Todos los
  usuarios existentes quedan con mes_modo = 'fijo'.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade a7c9e1b3d5f8`: borra patrones_persona, borra cobros_persona y
  sus índices, y quita el CHECK y la columna mes_modo de usuarios.

Revision ID: b5d7f9a1c3e6
Revises: a7c9e1b3d5f8
Create Date: 2026-12-28 22:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b5d7f9a1c3e6"
down_revision: Union[str, Sequence[str], None] = "a7c9e1b3d5f8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECK_MES_MODO = "mes_modo IN ('fijo', 'cobro')"
_CHECK_FORMA = (
    "forma IN ('mes', 'quincena', 'semana', 'cada_14', 'dia_o_trabajo', 'sin_fecha')"
)
_CHECK_ESTADO = "estado IN ('activo', 'terminado', 'no_es_fijo')"
_CHECK_MONEDA = "moneda IN ('ARS', 'USD')"
_CHECK_DIAS = (
    "(desde_dia IS NULL AND hasta_dia IS NULL) OR "
    "(desde_dia BETWEEN 1 AND 31 AND hasta_dia BETWEEN 1 AND 31)"
)
_CHECK_DIA_SEMANA = "dia_semana IS NULL OR dia_semana BETWEEN 0 AND 6"


def upgrade() -> None:
    """Agrega mes_modo a usuarios y crea cobros_persona y patrones_persona."""
    bind = op.get_bind()
    es_pg = bind.dialect.name == "postgresql"

    with op.batch_alter_table("usuarios") as batch:
        batch.add_column(
            sa.Column(
                "mes_modo",
                sa.String(length=10),
                nullable=False,
                server_default="fijo",
            )
        )
        batch.create_check_constraint("ck_usuarios_mes_modo", _CHECK_MES_MODO)

    op.create_table(
        "cobros_persona",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("nombre", sa.String(length=40), nullable=True),
        sa.Column("forma", sa.String(length=20), nullable=False),
        sa.Column("regla", sa.String(length=30), nullable=True),
        sa.Column("ajuste", sa.String(length=10), nullable=True),
        sa.Column("desde_dia", sa.Integer(), nullable=True),
        sa.Column("hasta_dia", sa.Integer(), nullable=True),
        sa.Column("dia_semana", sa.Integer(), nullable=True),
        sa.Column(
            "moneda", sa.String(length=3), nullable=False, server_default="ARS"
        ),
        sa.Column("categoria_id", sa.UUID(), nullable=True),
        sa.Column("subcategoria_id", sa.UUID(), nullable=True),
        sa.Column(
            "arranca_mes",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "estado", sa.String(length=20), nullable=False, server_default="activo"
        ),
        sa.Column(
            "fecha_dicha",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("junto_con_id", sa.UUID(), nullable=True),
        sa.Column(
            "creado_en",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "actualizado_en",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["categoria_id"], ["categorias.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["subcategoria_id"], ["subcategorias.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["junto_con_id"], ["cobros_persona.id"], ondelete="SET NULL"
        ),
        sa.CheckConstraint(_CHECK_FORMA, name="ck_cobros_persona_forma"),
        sa.CheckConstraint(_CHECK_ESTADO, name="ck_cobros_persona_estado"),
        sa.CheckConstraint(_CHECK_MONEDA, name="ck_cobros_persona_moneda"),
        sa.CheckConstraint(_CHECK_DIAS, name="ck_cobros_persona_dias"),
        sa.CheckConstraint(_CHECK_DIA_SEMANA, name="ck_cobros_persona_dia_semana"),
    )
    op.create_index(
        "ix_cobros_persona_usuario_id",
        "cobros_persona",
        ["usuario_id"],
        unique=False,
    )
    op.create_index(
        "uq_cobros_persona_arranca_mes",
        "cobros_persona",
        ["usuario_id"],
        unique=True,
        postgresql_where=sa.text("arranca_mes AND estado = 'activo'"),
        sqlite_where=sa.text("arranca_mes AND estado = 'activo'"),
    )
    if es_pg:
        op.execute("ALTER TABLE public.cobros_persona ENABLE ROW LEVEL SECURITY")

    op.create_table(
        "patrones_persona",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("tema", sa.String(length=30), nullable=False),
        sa.Column("clave", sa.String(length=120), nullable=False),
        sa.Column("datos", sa.JSON(), nullable=False),
        sa.Column("casos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("hasta_fecha", sa.Date(), nullable=True),
        sa.Column(
            "actualizado_en",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "usuario_id",
            "tema",
            "clave",
            name="uq_patrones_persona_usuario_tema_clave",
        ),
    )
    if es_pg:
        op.execute("ALTER TABLE public.patrones_persona ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Quita patrones_persona, cobros_persona y mes_modo de usuarios."""
    op.drop_table("patrones_persona")
    op.drop_index("uq_cobros_persona_arranca_mes", table_name="cobros_persona")
    op.drop_index("ix_cobros_persona_usuario_id", table_name="cobros_persona")
    op.drop_table("cobros_persona")

    with op.batch_alter_table("usuarios") as batch:
        batch.drop_constraint("ck_usuarios_mes_modo", type_="check")
        batch.drop_column("mes_modo")
