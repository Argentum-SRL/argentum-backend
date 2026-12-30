"""Agrega ciclo_anterior a usuarios para conservar los meses previos a inicios_mes (S6).

Qué hace:
- Agrega la columna nullable `ciclo_anterior` (String(80)) en `usuarios`, que guarda el día
  de siempre ("tipo|valor|ajuste") vigente antes de cambiar el día al del cobro elegido.

Invariante de datos:
- No modifica ningún saldo, transacción ni fila existente. Todas las personas arrancan con
  `ciclo_anterior` en NULL y siguen viendo exactamente las mismas fechas.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade d7f9b1c3e5a8`: elimina la columna `ciclo_anterior` de `usuarios`.

Revision ID: e8a0c2d4f6b9
Revises: d7f9b1c3e5a8
Create Date: 2026-12-29 22:30:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e8a0c2d4f6b9"
down_revision: Union[str, Sequence[str], None] = "d7f9b1c3e5a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Agrega la columna ciclo_anterior (nullable) a usuarios."""
    op.add_column(
        "usuarios",
        sa.Column("ciclo_anterior", sa.String(length=80), nullable=True),
    )


def downgrade() -> None:
    """Quita la columna ciclo_anterior de usuarios."""
    op.drop_column("usuarios", "ciclo_anterior")
