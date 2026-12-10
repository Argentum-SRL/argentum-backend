"""Agrega billeteras.fecha_tna: día en que se cargó o confirmó la tasa manual (VE).

Qué hace:
- Agrega la columna billeteras.fecha_tna DATE (puede ser nula).
- A las cuentas que ya tienen tasa manual (tna no nula) y no son plazo fijo
  (pf_monto nulo) les pone el día de la migración, así el recordatorio de los
  30 días arranca desde hoy y no aparece de golpe.

Invariante de datos:
- No modifica ningún saldo, ninguna tasa, ningún id ni ninguna otra columna.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade c5d9e3a7f1b2`: elimina la columna fecha_tna de
  billeteras. Las demás columnas y datos quedan intactos.

Revision ID: e7f1a3c5b9d2
Revises: c5d9e3a7f1b2
Create Date: 2026-12-10 02:30:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "e7f1a3c5b9d2"
down_revision = "c5d9e3a7f1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Agrega fecha_tna y la completa en las cuentas con tasa manual."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("billeteras") as batch_op:
            batch_op.add_column(sa.Column("fecha_tna", sa.Date(), nullable=True))
    else:
        op.add_column("billeteras", sa.Column("fecha_tna", sa.Date(), nullable=True))
    op.execute(
        "UPDATE billeteras SET fecha_tna = CURRENT_DATE "
        "WHERE tna IS NOT NULL AND pf_monto IS NULL"
    )


def downgrade() -> None:
    """Quita la columna fecha_tna de billeteras."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("billeteras") as batch_op:
            batch_op.drop_column("fecha_tna")
    else:
        op.drop_column("billeteras", "fecha_tna")
