"""Consumos por unidades y regla de lo que nadie marcó en división de gastos (7.14 D4).

Qué hace:
- Agrega items_gasto_division.unidades (Integer NULL) con el CHECK
  ck_items_gasto_division_unidades (unidades IS NULL OR (unidades BETWEEN 1 AND 999)).
- Agrega partes_gasto_division.sin_marcar (Boolean NOT NULL, por defecto false): marca quiénes
  pagan lo que nadie marcó en un gasto por consumo (si nadie lo tiene, va entre todos).

Invariante de datos:
- No modifica ninguna fila existente: unidades nace en NULL y sin_marcar nace en false.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade b4d6f8a0c2e5`: quita las dos columnas y el CHECK de unidades.
  Al bajar, los montos ya calculados de cada parte en partes_gasto_division quedan igual.

Revision ID: c1e3a5d7f9b4
Revises: b4d6f8a0c2e5
Create Date: 2026-12-31 01:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c1e3a5d7f9b4"
down_revision: Union[str, Sequence[str], None] = "b4d6f8a0c2e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CK_ITEM_UNIDADES = "unidades IS NULL OR (unidades BETWEEN 1 AND 999)"


def upgrade() -> None:
    """Agrega unidades a items y sin_marcar a partes sin tocar filas existentes."""
    es_pg = op.get_bind().dialect.name == "postgresql"

    if es_pg:
        op.add_column(
            "items_gasto_division",
            sa.Column("unidades", sa.Integer(), nullable=True),
        )
        op.create_check_constraint(
            "ck_items_gasto_division_unidades",
            "items_gasto_division",
            _CK_ITEM_UNIDADES,
        )

        op.add_column(
            "partes_gasto_division",
            sa.Column("sin_marcar", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )
    else:
        with op.batch_alter_table("items_gasto_division") as batch_op:
            batch_op.add_column(sa.Column("unidades", sa.Integer(), nullable=True))
            batch_op.create_check_constraint(
                "ck_items_gasto_division_unidades", _CK_ITEM_UNIDADES
            )

        with op.batch_alter_table("partes_gasto_division") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "sin_marcar", sa.Boolean(), server_default=sa.text("false"), nullable=False
                )
            )


def downgrade() -> None:
    """Vuelve exactamente al esquema de b4d6f8a0c2e5; los montos de cada parte quedan igual."""
    es_pg = op.get_bind().dialect.name == "postgresql"

    if es_pg:
        op.drop_column("partes_gasto_division", "sin_marcar")

        op.drop_constraint(
            "ck_items_gasto_division_unidades", "items_gasto_division", type_="check"
        )
        op.drop_column("items_gasto_division", "unidades")
    else:
        with op.batch_alter_table("partes_gasto_division") as batch_op:
            batch_op.drop_column("sin_marcar")

        with op.batch_alter_table("items_gasto_division") as batch_op:
            batch_op.drop_constraint("ck_items_gasto_division_unidades", type_="check")
            batch_op.drop_column("unidades")
