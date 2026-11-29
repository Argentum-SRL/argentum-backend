"""Reconciliar modelos ORM con la base real (fase_j4a_reglas_unicas).

Elimina los únicos dos elementos sin uso en app/:
- tabla analisis_ia (y sus índices)
- columna transacciones.es_reintegro

No toca respaldo_categorias_a5f6 ni respaldo_periodos_a6b7 (decisión D-J3R).

Revision ID: c8d9e0f1a2b3
Revises: b7c8d9e0f1a2
Create Date: 2026-11-29 02:15:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "c8d9e0f1a2b3"
down_revision: Union[str, Sequence[str], None] = "b7c8d9e0f1a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Elimina la tabla sin uso analisis_ia y la columna transacciones.es_reintegro."""
    op.execute(sa.text("DROP TABLE IF EXISTS analisis_ia"))
    op.execute(
        sa.text("ALTER TABLE transacciones DROP COLUMN IF EXISTS es_reintegro")
    )


def downgrade() -> None:
    """Recrea el esquema vacío de analisis_ia y la columna transacciones.es_reintegro."""
    op.execute(
        sa.text(
            "ALTER TABLE transacciones "
            "ADD COLUMN IF NOT EXISTS es_reintegro BOOLEAN NOT NULL DEFAULT false"
        )
    )
    op.create_table(
        "analisis_ia",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("usuario_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "tipo_analisis",
            sa.String(length=30),
            server_default=sa.text("'completo'::character varying"),
            nullable=False,
        ),
        sa.Column("ciclos_analizados", sa.Integer(), nullable=False),
        sa.Column("periodo_inicio", sa.Date(), nullable=False),
        sa.Column("periodo_fin", sa.Date(), nullable=False),
        sa.Column(
            "perfil_detectado",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "payload_enviado",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("resultado", sa.Text(), nullable=True),
        sa.Column(
            "resultado_secciones",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "estado",
            sa.String(length=20),
            server_default=sa.text("'pendiente'::character varying"),
            nullable=False,
        ),
        sa.Column("error_detalle", sa.Text(), nullable=True),
        sa.Column(
            "modelo_usado",
            sa.String(length=50),
            server_default=sa.text("'gpt-4o-mini'::character varying"),
            nullable=False,
        ),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("costo_usd", sa.Numeric(precision=10, scale=6), nullable=True),
        sa.Column(
            "generado_por",
            sa.String(length=20),
            server_default=sa.text("'manual'::character varying"),
            nullable=False,
        ),
        sa.Column(
            "creado_en",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["usuario_id"],
            ["usuarios.id"],
            name="analisis_ia_usuario_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="analisis_ia_pkey"),
    )
    op.execute(
        sa.text(
            "CREATE INDEX ix_analisis_ia_creado_en_desc "
            "ON analisis_ia (creado_en DESC)"
        )
    )
    op.create_index("ix_analisis_ia_tipo_analisis", "analisis_ia", ["tipo_analisis"])
    op.create_index("ix_analisis_ia_usuario_id", "analisis_ia", ["usuario_id"])
    op.create_index(
        "ix_analisis_ia_usuario_periodo_tipo",
        "analisis_ia",
        ["usuario_id", "periodo_fin", "tipo_analisis"],
    )
