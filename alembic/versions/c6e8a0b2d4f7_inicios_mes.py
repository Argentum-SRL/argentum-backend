"""Crea la tabla inicios_mes para los comienzos de mes que siguen al cobro (S3).

Qué hace:
- Crea la tabla inicios_mes con usuario_id (CASCADE), fecha, origen ('cobro', 'siempre' o
  'persona'), transaccion_id opcional (SET NULL) y creado_en.
- Agrega el CHECK ck_inicios_mes_origen, la unicidad uq_inicios_mes_usuario_fecha sobre
  (usuario_id, fecha), el índice parcial ix_inicios_mes_transaccion_id y RLS en PostgreSQL.

Invariante de datos:
- No modifica ningún saldo, ninguna transacción ni ninguna tabla existente. Quien sigue en
  mes_modo = 'fijo' no tiene filas en inicios_mes y no cambia en nada.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade b5d7f9a1c3e6`: borra el índice ix_inicios_mes_transaccion_id y
  la tabla inicios_mes.

Revision ID: c6e8a0b2d4f7
Revises: b5d7f9a1c3e6
Create Date: 2026-12-29 01:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c6e8a0b2d4f7"
down_revision: Union[str, Sequence[str], None] = "b5d7f9a1c3e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECK_ORIGEN = "origen IN ('cobro', 'siempre', 'persona')"


def upgrade() -> None:
    """Crea la tabla inicios_mes, sus restricciones, índice parcial y RLS."""
    bind = op.get_bind()
    es_pg = bind.dialect.name == "postgresql"

    op.create_table(
        "inicios_mes",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("fecha", sa.Date(), nullable=False),
        sa.Column("origen", sa.String(length=10), nullable=False),
        sa.Column("transaccion_id", sa.UUID(), nullable=True),
        sa.Column(
            "creado_en",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["transaccion_id"], ["transacciones.id"], ondelete="SET NULL"
        ),
        sa.CheckConstraint(_CHECK_ORIGEN, name="ck_inicios_mes_origen"),
        sa.UniqueConstraint(
            "usuario_id",
            "fecha",
            name="uq_inicios_mes_usuario_fecha",
        ),
    )
    op.create_index(
        "ix_inicios_mes_transaccion_id",
        "inicios_mes",
        ["transaccion_id"],
        unique=False,
        postgresql_where=sa.text("transaccion_id IS NOT NULL"),
        sqlite_where=sa.text("transaccion_id IS NOT NULL"),
    )
    if es_pg:
        op.execute("ALTER TABLE public.inicios_mes ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Quita el índice parcial y la tabla inicios_mes."""
    op.drop_index("ix_inicios_mes_transaccion_id", table_name="inicios_mes")
    op.drop_table("inicios_mes")
