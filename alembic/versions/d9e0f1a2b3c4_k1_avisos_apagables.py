"""Agregar interruptores de avisos apagables (fase_k1_textos_ayuda_avisos).

Suma 7 columnas booleanas (default true, nullable False) en
configuracion_notificaciones: cuota_vence_activo, presupuestos_activo,
suscripcion_hoy_activo, factura_vence_activo, resumen_impago_activo,
reintegro_pendiente_activo y consejos_activo. Copia el estado previo de
cuota_vence_web hacia cuota_vence_activo para no reactivar avisos apagados,
y deja presupuestos_activo en true.

Revision ID: d9e0f1a2b3c4
Revises: c8d9e0f1a2b3
Create Date: 2026-11-30 23:25:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d9e0f1a2b3c4"
down_revision: Union[str, Sequence[str], None] = "c8d9e0f1a2b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNAS_NUEVAS = (
    "cuota_vence_activo",
    "presupuestos_activo",
    "suscripcion_hoy_activo",
    "factura_vence_activo",
    "resumen_impago_activo",
    "reintegro_pendiente_activo",
    "consejos_activo",
)


def upgrade() -> None:
    """Agrega las 7 columnas de interruptores en configuracion_notificaciones."""
    for nombre in COLUMNAS_NUEVAS:
        op.add_column(
            "configuracion_notificaciones",
            sa.Column(
                nombre,
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
        )
    op.execute(
        "UPDATE configuracion_notificaciones "
        "SET cuota_vence_activo = cuota_vence_web"
    )
    op.execute(
        "UPDATE configuracion_notificaciones "
        "SET presupuestos_activo = true"
    )


def downgrade() -> None:
    """Elimina las 7 columnas de interruptores agregadas en upgrade."""
    existentes = {
        c["name"]
        for c in sa.inspect(op.get_bind()).get_columns(
            "configuracion_notificaciones"
        )
    }
    for nombre in reversed(COLUMNAS_NUEVAS):
        if nombre in existentes:
            op.drop_column("configuracion_notificaciones", nombre)
