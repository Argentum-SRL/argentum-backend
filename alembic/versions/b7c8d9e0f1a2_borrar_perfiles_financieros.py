# -*- coding: utf-8 -*-
"""borrar tablas perfiles_financieros e historial_perfiles_financieros

Revision ID: b7c8d9e0f1a2
Revises: a5b6c7d8e9f0
Create Date: 2026-11-27

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "b7c8d9e0f1a2"
down_revision: Union[str, Sequence[str], None] = "a5b6c7d8e9f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS historial_perfiles_financieros")
    op.execute("DROP TABLE IF EXISTS perfiles_financieros")


def downgrade() -> None:
    op.create_table(
        "perfiles_financieros",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("usuario_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "consistencia_registro",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "ultima_actualizacion",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "fecha_creacion",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "tasa_ahorro_ars",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "tasa_ahorro_usd",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "ratio_cuotas_ars",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "ratio_cuotas_usd",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.ForeignKeyConstraint(
            ["usuario_id"],
            ["usuarios.id"],
            name="perfiles_financieros_usuario_id_fkey",
        ),
        sa.PrimaryKeyConstraint("id", name="perfiles_financieros_pkey"),
        sa.UniqueConstraint(
            "usuario_id",
            name="perfiles_financieros_usuario_id_key",
        ),
    )

    op.create_table(
        "historial_perfiles_financieros",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("usuario_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("periodo_inicio", sa.Date(), nullable=False),
        sa.Column("periodo_fin", sa.Date(), nullable=False),
        sa.Column(
            "consistencia_registro",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "fecha_snapshot",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "tasa_ahorro_ars",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "tasa_ahorro_usd",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "ratio_cuotas_ars",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.Column(
            "ratio_cuotas_usd",
            sa.Numeric(precision=6, scale=4),
            nullable=True,
        ),
        sa.ForeignKeyConstraint(
            ["usuario_id"],
            ["usuarios.id"],
            name="historial_perfiles_financieros_usuario_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "id",
            name="historial_perfiles_financieros_pkey",
        ),
    )
    op.create_index(
        "ix_historial_perfiles_periodo_inicio",
        "historial_perfiles_financieros",
        ["periodo_inicio"],
        unique=False,
    )
    op.create_index(
        "ix_historial_perfiles_usuario_id",
        "historial_perfiles_financieros",
        ["usuario_id"],
        unique=False,
    )
