"""Agrega aportes_en_cuentas a metas para metas respaldadas por cuentas (V2c).

Qué hace:
- Agrega la columna metas.aportes_en_cuentas NUMERIC(15, 2) NOT NULL con
  server_default '0' (todas las metas existentes quedan en 0).
- Agrega la restricción CHECK ck_metas_aportes_en_cuentas
  (aportes_en_cuentas >= 0).

Invariante de datos:
- No modifica ningún saldo, ningún id ni ningún monto_actual de metas ni de
  otras tablas.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade a7c3e9b1d5f2`: quita la restricción CHECK
  ck_metas_aportes_en_cuentas y elimina la columna aportes_en_cuentas de
  metas. Las columnas y datos previos quedan intactos.

Revision ID: c5d9e3a7f1b2
Revises: a7c3e9b1d5f2
Create Date: 2026-12-03 15:32:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "c5d9e3a7f1b2"
down_revision = "a7c3e9b1d5f2"
branch_labels = None
depends_on = None

_CHECK_NOMBRE = "ck_metas_aportes_en_cuentas"
_CHECK_EXPRESION = "aportes_en_cuentas >= 0"


def upgrade() -> None:
    """Agrega la columna aportes_en_cuentas y su CHECK a metas."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("metas") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "aportes_en_cuentas",
                    sa.Numeric(15, 2),
                    nullable=False,
                    server_default="0",
                )
            )
            batch_op.create_check_constraint(
                _CHECK_NOMBRE,
                _CHECK_EXPRESION,
            )
    else:
        op.add_column(
            "metas",
            sa.Column(
                "aportes_en_cuentas",
                sa.Numeric(15, 2),
                nullable=False,
                server_default="0",
            ),
        )
        op.create_check_constraint(
            _CHECK_NOMBRE,
            "metas",
            _CHECK_EXPRESION,
        )


def downgrade() -> None:
    """Quita el CHECK y la columna aportes_en_cuentas de metas."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("metas") as batch_op:
            batch_op.drop_constraint(_CHECK_NOMBRE, type_="check")
            batch_op.drop_column("aportes_en_cuentas")
    else:
        op.drop_constraint(_CHECK_NOMBRE, "metas", type_="check")
        op.drop_column("metas", "aportes_en_cuentas")
