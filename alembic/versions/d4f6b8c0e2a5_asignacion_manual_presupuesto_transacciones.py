"""Permite asignar manualmente una transacción a un presupuesto o excluirla de presupuestos.

Qué hace:
- Agrega a transacciones la columna presupuesto_id (FK opcional a presupuestos.id con ON DELETE SET NULL)
  y su índice parcial ix_transacciones_presupuesto_id.
- Agrega a transacciones la columna excluir_presupuestos (BOOLEAN NOT NULL DEFAULT false).
- Agrega el CHECK ck_transacciones_presupuesto_exclusivo para impedir que una transacción tenga
  al mismo tiempo excluir_presupuestos = true y presupuesto_id no nulo.

Invariante de datos:
- No modifica ningún monto ni fila existente. Todas las transacciones previas quedan con
  presupuesto_id = NULL y excluir_presupuestos = false (comportamiento automático por categoría).

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade c3e5a7b9d1f4`: quita el índice, el CHECK y las dos columnas.

Revision ID: d4f6b8c0e2a5
Revises: c3e5a7b9d1f4
Create Date: 2026-12-27 17:15:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID

revision: str = "d4f6b8c0e2a5"
down_revision: Union[str, Sequence[str], None] = "c3e5a7b9d1f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECK_EXCLUSIVO = "NOT (excluir_presupuestos AND presupuesto_id IS NOT NULL)"


def upgrade() -> None:
    """Agrega asignación manual y exclusión de presupuestos en transacciones."""
    with op.batch_alter_table("transacciones") as batch:
        batch.add_column(
            sa.Column(
                "presupuesto_id",
                PGUUID(as_uuid=True),
                sa.ForeignKey("presupuestos.id", ondelete="SET NULL"),
                nullable=True,
            )
        )
        batch.add_column(
            sa.Column(
                "excluir_presupuestos",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            )
        )
        batch.create_check_constraint(
            "ck_transacciones_presupuesto_exclusivo",
            _CHECK_EXCLUSIVO,
        )
    op.create_index(
        "ix_transacciones_presupuesto_id",
        "transacciones",
        ["presupuesto_id"],
        postgresql_where=sa.text("presupuesto_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Quita el índice, el CHECK y las columnas de asignación/exclusión de presupuesto."""
    op.drop_index("ix_transacciones_presupuesto_id", table_name="transacciones")
    with op.batch_alter_table("transacciones") as batch:
        batch.drop_constraint("ck_transacciones_presupuesto_exclusivo", type_="check")
        batch.drop_column("excluir_presupuestos")
        batch.drop_column("presupuesto_id")
