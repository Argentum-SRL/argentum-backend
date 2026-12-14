"""Agrega el tipo de notificación AVISO_CUENTA (V6, decisiones 16A y 1A).

Qué hace:
- Suma el valor AVISO_CUENTA al tipo tipo_notificacion_sa_enum: el aviso del mes de la
  campana sobre una cuenta (plata que no rinde, por encima del tope, que rinde menos que
  la inflación o con comisiones).

Invariante de datos:
- No modifica ningún saldo, ninguna fila ni ninguna otra columna.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade e7f1a3c5b9d2`: borra los avisos de ese tipo (el código viejo
  no los conoce). PostgreSQL no permite sacar un valor de un tipo: AVISO_CUENTA queda en el
  tipo sin uso y volver a subir no falla (ADD VALUE IF NOT EXISTS).

Revision ID: f3a5c7e9b1d4
Revises: e7f1a3c5b9d2
Create Date: 2026-12-10 22:00:00.000000
"""
from alembic import op

revision = "f3a5c7e9b1d4"
down_revision = "e7f1a3c5b9d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Suma AVISO_CUENTA al tipo de las notificaciones."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("COMMIT")
        op.execute(
            "ALTER TYPE tipo_notificacion_sa_enum ADD VALUE IF NOT EXISTS 'AVISO_CUENTA';"
        )


def downgrade() -> None:
    """Borra los avisos AVISO_CUENTA (el valor del tipo queda sin uso)."""
    op.execute("DELETE FROM notificaciones WHERE tipo = 'AVISO_CUENTA'")
