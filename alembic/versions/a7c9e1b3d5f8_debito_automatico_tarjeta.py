"""Agrega configuración de débito automático por tarjeta de crédito.

Qué hace:
- Agrega a tarjetas_credito las columnas debito_automatico (booleano, NOT NULL, por defecto
  false), debito_automatico_monto (texto de hasta 10 caracteres, NOT NULL, por defecto 'total'),
  debito_automatico_billetera_id (UUID, FK a billeteras.id con ondelete SET NULL, nullable),
  debito_automatico_dolares (texto de hasta 10 caracteres, NOT NULL, por defecto 'pesos'),
  debito_automatico_billetera_usd_id (UUID, FK a billeteras.id con ondelete SET NULL, nullable),
  debito_automatico_ultimo (Date, nullable) y debito_automatico_desde (Date, nullable). Son siete
  columnas.
- Agrega los CHECK ck_tarjetas_credito_debito_automatico_monto ('total' o 'minimo') y
  ck_tarjetas_credito_debito_automatico_dolares ('pesos', 'dolares' o 'no').

Invariante de datos:
- No modifica ningún saldo, ninguna transacción ni ninguna columna existente. Todas las
  tarjetas existentes quedan con débito automático apagado (false), monto 'total', dólares
  'pesos' y las cuentas y fechas en NULL.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade f4a6c8e0b2d7`: quita los dos CHECK, las dos FKs y las siete
  columnas de tarjetas_credito.

Revision ID: a7c9e1b3d5f8
Revises: f4a6c8e0b2d7
Create Date: 2026-12-28 15:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a7c9e1b3d5f8"
down_revision: Union[str, Sequence[str], None] = "f4a6c8e0b2d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECK_MONTO = "debito_automatico_monto IN ('total', 'minimo')"
_CHECK_DOLARES = "debito_automatico_dolares IN ('pesos', 'dolares', 'no')"


def upgrade() -> None:
    """Agrega columnas, FKs y CHECKs de débito automático a tarjetas_credito."""
    with op.batch_alter_table("tarjetas_credito") as batch:
        batch.add_column(
            sa.Column(
                "debito_automatico",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            )
        )
        batch.add_column(
            sa.Column(
                "debito_automatico_monto",
                sa.String(length=10),
                nullable=False,
                server_default="total",
            )
        )
        batch.add_column(
            sa.Column("debito_automatico_billetera_id", sa.UUID(), nullable=True)
        )
        batch.add_column(
            sa.Column(
                "debito_automatico_dolares",
                sa.String(length=10),
                nullable=False,
                server_default="pesos",
            )
        )
        batch.add_column(
            sa.Column("debito_automatico_billetera_usd_id", sa.UUID(), nullable=True)
        )
        batch.add_column(
            sa.Column("debito_automatico_ultimo", sa.Date(), nullable=True)
        )
        batch.add_column(
            sa.Column("debito_automatico_desde", sa.Date(), nullable=True)
        )
        batch.create_foreign_key(
            "fk_tarjetas_credito_debito_automatico_billetera_id",
            "billeteras",
            ["debito_automatico_billetera_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_foreign_key(
            "fk_tarjetas_credito_debito_automatico_billetera_usd_id",
            "billeteras",
            ["debito_automatico_billetera_usd_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_check_constraint(
            "ck_tarjetas_credito_debito_automatico_monto",
            _CHECK_MONTO,
        )
        batch.create_check_constraint(
            "ck_tarjetas_credito_debito_automatico_dolares",
            _CHECK_DOLARES,
        )


def downgrade() -> None:
    """Quita los CHECKs, las FKs y las siete columnas de débito automático."""
    with op.batch_alter_table("tarjetas_credito") as batch:
        batch.drop_constraint(
            "ck_tarjetas_credito_debito_automatico_dolares", type_="check"
        )
        batch.drop_constraint(
            "ck_tarjetas_credito_debito_automatico_monto", type_="check"
        )
        batch.drop_constraint(
            "fk_tarjetas_credito_debito_automatico_billetera_usd_id",
            type_="foreignkey",
        )
        batch.drop_constraint(
            "fk_tarjetas_credito_debito_automatico_billetera_id",
            type_="foreignkey",
        )
        batch.drop_column("debito_automatico_desde")
        batch.drop_column("debito_automatico_ultimo")
        batch.drop_column("debito_automatico_billetera_usd_id")
        batch.drop_column("debito_automatico_dolares")
        batch.drop_column("debito_automatico_billetera_id")
        batch.drop_column("debito_automatico_monto")
        batch.drop_column("debito_automatico")
