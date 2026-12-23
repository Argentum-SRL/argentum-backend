"""Recuerda en la compra el pago de resumen que ya descontó su reintegro.

Qué hace:
- Agrega a transacciones la columna reintegro_pago_id (UUID, FK a transacciones.id con
  ondelete SET NULL, puede quedar vacía) y su índice parcial ix_transacciones_reintegro_pago_id
  (WHERE reintegro_pago_id IS NOT NULL).
- Agrega a transacciones la columna reintegro_resumen (texto de hasta 10 caracteres, puede
  quedar vacía) con el CHECK ck_transacciones_reintegro_resumen ('pagado' o 'siguiente').
- Agrega a transacciones la columna reintegro_vencimiento (Date, puede quedar vacía) con el
  vencimiento original del resumen en que entró el reintegro.

Invariante de datos:
- No modifica ningún saldo, ninguna fila ni ninguna columna existente. Las tres columnas nuevas
  quedan en NULL en todas las transacciones existentes.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade c3e5a7b9d1f4`: quita el índice parcial, el CHECK, la FK y las tres
  columnas de transacciones.

Revision ID: f4a6c8e0b2d7
Revises: c3e5a7b9d1f4
Create Date: 2026-12-23 12:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f4a6c8e0b2d7"
down_revision: Union[str, Sequence[str], None] = "c3e5a7b9d1f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECK_REINTEGRO_RESUMEN = "reintegro_resumen IS NULL OR reintegro_resumen IN ('pagado', 'siguiente')"


def upgrade() -> None:
    """Agrega reintegro_pago_id, reintegro_resumen y reintegro_vencimiento a transacciones."""
    with op.batch_alter_table("transacciones") as batch:
        batch.add_column(sa.Column("reintegro_pago_id", sa.UUID(), nullable=True))
        batch.add_column(sa.Column("reintegro_resumen", sa.String(length=10), nullable=True))
        batch.add_column(sa.Column("reintegro_vencimiento", sa.Date(), nullable=True))
        batch.create_foreign_key(
            "fk_transacciones_reintegro_pago_id",
            "transacciones",
            ["reintegro_pago_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_check_constraint(
            "ck_transacciones_reintegro_resumen",
            _CHECK_REINTEGRO_RESUMEN,
        )
    op.create_index(
        "ix_transacciones_reintegro_pago_id",
        "transacciones",
        ["reintegro_pago_id"],
        postgresql_where=sa.text("reintegro_pago_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Quita el índice parcial, el CHECK, la FK y las tres columnas de transacciones."""
    op.drop_index(
        "ix_transacciones_reintegro_pago_id",
        table_name="transacciones",
        postgresql_where=sa.text("reintegro_pago_id IS NOT NULL"),
    )
    with op.batch_alter_table("transacciones") as batch:
        batch.drop_constraint("ck_transacciones_reintegro_resumen", type_="check")
        batch.drop_constraint("fk_transacciones_reintegro_pago_id", type_="foreignkey")
        batch.drop_column("reintegro_vencimiento")
        batch.drop_column("reintegro_resumen")
        batch.drop_column("reintegro_pago_id")
