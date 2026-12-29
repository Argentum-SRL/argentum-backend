"""Crea la tabla respuestas_cobro y el interruptor de preguntas sobre cobros (S4).

Qué hace:
- Crea la tabla respuestas_cobro con usuario_id (CASCADE), tipo ('cobro', 'cambio_monto',
  'cambio_fecha' o 'ofrecer_modo'), clave, respuesta opcional, preguntada_en,
  respondida_en y volver_a_preguntar, con CHECK ck_respuestas_cobro_tipo, unicidad
  uq_respuestas_cobro_usuario_tipo_clave y RLS en PostgreSQL.
- Agrega la columna preguntas_cobro_activo (Boolean NOT NULL DEFAULT true) en
  configuracion_notificaciones.
- Suma el valor PREGUNTA_COBRO al tipo tipo_notificacion_sa_enum en PostgreSQL.

Invariante de datos:
- No modifica ningún saldo, ninguna transacción ni ninguna fila existente. Quien no tiene
  filas en respuestas_cobro conserva exactamente el mismo comportamiento.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade c6e8a0b2d4f7`: borra las notificaciones PREGUNTA_COBRO, quita
  la columna preguntas_cobro_activo y elimina la tabla respuestas_cobro. El valor
  PREGUNTA_COBRO queda en el tipo enum sin uso.

Revision ID: d7f9b1c3e5a8
Revises: c6e8a0b2d4f7
Create Date: 2026-12-29 14:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d7f9b1c3e5a8"
down_revision: Union[str, Sequence[str], None] = "c6e8a0b2d4f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECK_TIPO = "tipo IN ('cobro', 'cambio_monto', 'cambio_fecha', 'ofrecer_modo')"


def upgrade() -> None:
    """Crea respuestas_cobro, suma preguntas_cobro_activo y agrega PREGUNTA_COBRO al enum."""
    bind = op.get_bind()
    es_pg = bind.dialect.name == "postgresql"

    op.create_table(
        "respuestas_cobro",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("tipo", sa.String(length=20), nullable=False),
        sa.Column("clave", sa.String(length=160), nullable=False),
        sa.Column("respuesta", sa.String(length=20), nullable=True),
        sa.Column(
            "preguntada_en",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("respondida_en", sa.DateTime(timezone=True), nullable=True),
        sa.Column("volver_a_preguntar", sa.Date(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"], ondelete="CASCADE"),
        sa.CheckConstraint(_CHECK_TIPO, name="ck_respuestas_cobro_tipo"),
        sa.UniqueConstraint(
            "usuario_id",
            "tipo",
            "clave",
            name="uq_respuestas_cobro_usuario_tipo_clave",
        ),
    )
    if es_pg:
        op.execute("ALTER TABLE public.respuestas_cobro ENABLE ROW LEVEL SECURITY")

    op.add_column(
        "configuracion_notificaciones",
        sa.Column(
            "preguntas_cobro_activo",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )

    if es_pg:
        op.execute("COMMIT")
        op.execute(
            "ALTER TYPE tipo_notificacion_sa_enum "
            "ADD VALUE IF NOT EXISTS 'PREGUNTA_COBRO';"
        )


def downgrade() -> None:
    """Borra avisos PREGUNTA_COBRO, quita preguntas_cobro_activo y borra respuestas_cobro."""
    op.execute("DELETE FROM notificaciones WHERE tipo = 'PREGUNTA_COBRO'")
    op.drop_column("configuracion_notificaciones", "preguntas_cobro_activo")
    op.drop_table("respuestas_cobro")
