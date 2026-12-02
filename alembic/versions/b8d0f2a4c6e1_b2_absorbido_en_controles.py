"""Agrega columna absorbido en ajustes_saldo para deshacer controles sin perder movimientos.

Guarda la suma con signo (+ entra plata, - sale) de los impactos de movimientos
cargados después de un control cuya fecha cae antes del control y que fueron a
saldo_inicial solo por culpa de ese control. Al borrar el último control se
devuelve ese impacto a saldo_actual y a saldo_inicial para que los saldos queden
como si ese control nunca hubiera existido.

Revision ID: b8d0f2a4c6e1
Revises: e0f1a2b3c4d5
Create Date: 2026-12-02 01:55:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b8d0f2a4c6e1"
down_revision: Union[str, Sequence[str], None] = "e0f1a2b3c4d5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Agrega la columna absorbido con valor por defecto 0 en ajustes_saldo."""
    op.add_column(
        "ajustes_saldo",
        sa.Column(
            "absorbido",
            sa.Numeric(15, 2),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    """Quita la columna absorbido de ajustes_saldo."""
    op.drop_column("ajustes_saldo", "absorbido")
