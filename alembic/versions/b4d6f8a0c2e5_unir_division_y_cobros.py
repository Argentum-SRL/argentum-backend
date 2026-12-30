"""
Une las dos cadenas de migraciones que salen de c3e5a7b9d1f4: la de división de gastos
(hasta f7c9e2a4b6d8) y la de cobros y el mes de cada persona (hasta e8a0c2d4f6b9).
No cambia tablas ni datos.

Revision ID: b4d6f8a0c2e5
Revises: f7c9e2a4b6d8, e8a0c2d4f6b9
Create Date: 2026-12-30
"""
from typing import Sequence, Union

revision: str = "b4d6f8a0c2e5"
down_revision: Union[str, Sequence[str], None] = ("f7c9e2a4b6d8", "e8a0c2d4f6b9")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Solo une las dos cadenas."""


def downgrade() -> None:
    """Solo vuelve a separar las dos cadenas."""
