"""Eliminar columna presupuesto_umbral_1_activo sin uso desde K2.

En K2 los avisos de presupuestos pasaron a gobernarse por presupuestos_activo
y alertas_porcentajes por presupuesto. Ningún servicio lee ni escribe
presupuesto_umbral_1_activo, por lo que se borra de configuracion_notificaciones.

Revision ID: e0f1a2b3c4d5
Revises: d9e0f1a2b3c4
Create Date: 2026-12-01 17:10:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e0f1a2b3c4d5"
down_revision: Union[str, Sequence[str], None] = "d9e0f1a2b3c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Borra la columna presupuesto_umbral_1_activo de configuracion_notificaciones."""
    op.drop_column("configuracion_notificaciones", "presupuesto_umbral_1_activo")


def downgrade() -> None:
    """Restaura presupuesto_umbral_1_activo con su definición booleana original."""
    op.add_column(
        "configuracion_notificaciones",
        sa.Column(
            "presupuesto_umbral_1_activo",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
