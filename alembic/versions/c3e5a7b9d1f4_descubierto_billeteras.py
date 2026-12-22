"""Guarda la respuesta del descubierto en cada billetera (7.1 T3).

Qué hace:
- Agrega a billeteras la columna descubierto (texto, puede quedar vacía) con su CHECK: la
  respuesta a "¿Tu banco te deja quedar en negativo?" ('si', 'no' o 'no_se').
- Agrega a deudas el índice único uq_deudas_descubierto_activo: un solo descubierto activo por
  billetera.

Invariante de datos:
- No modifica ningún saldo, ninguna fila ni ninguna columna existente. La columna nueva queda en
  NULL en todas las billeteras (nadie contestó todavía) y hoy no hay ninguna deuda de tipo
  descubierto, así que el índice no choca con nada.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade d7b3e9f1a5c8`: quita el índice de deudas, el CHECK y la columna
  de billeteras.

Revision ID: c3e5a7b9d1f4
Revises: d7b3e9f1a5c8
Create Date: 2026-12-17 20:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c3e5a7b9d1f4"
down_revision: Union[str, Sequence[str], None] = "d7b3e9f1a5c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECK_DESCUBIERTO = "descubierto IS NULL OR descubierto IN ('si', 'no', 'no_se')"
_DONDE_DESCUBIERTO_ACTIVO = "tipo = 'descubierto' AND estado = 'activa'"


def upgrade() -> None:
    """Agrega la respuesta del descubierto y un solo descubierto activo por billetera."""
    with op.batch_alter_table("billeteras") as batch:
        batch.add_column(sa.Column("descubierto", sa.String(length=6), nullable=True))
        batch.create_check_constraint("ck_billeteras_descubierto", _CHECK_DESCUBIERTO)
    op.create_index(
        "uq_deudas_descubierto_activo",
        "deudas",
        ["billetera_id"],
        unique=True,
        postgresql_where=sa.text(_DONDE_DESCUBIERTO_ACTIVO),
        sqlite_where=sa.text(_DONDE_DESCUBIERTO_ACTIVO),
    )


def downgrade() -> None:
    """Quita el índice de deudas, el CHECK y la columna de billeteras."""
    op.drop_index("uq_deudas_descubierto_activo", table_name="deudas")
    with op.batch_alter_table("billeteras") as batch:
        batch.drop_constraint("ck_billeteras_descubierto", type_="check")
        batch.drop_column("descubierto")
