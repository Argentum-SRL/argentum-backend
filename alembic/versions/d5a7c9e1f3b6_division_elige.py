"""Opciones para que la persona elija en división de gastos: perdonar y anotar o no (7.14 D2).

Qué hace:
- Agrega pases_division.tipo ('pase' o 'perdon', por defecto 'pase') con su CHECK.
- Agrega participantes_division.anotar ('siempre', 'preguntar' o 'nunca', por defecto 'siempre')
  con su CHECK.
- Agrega anotaciones_division.anotar (Boolean NULL, por defecto true): True se anota, False solo
  la deuda, NULL falta decidir.
- Amplía ck_anotaciones_division_estado sumando 'por_decidir' y 'no_anotado'.

Invariante de datos:
- No modifica ninguna fila existente: las columnas nuevas nacen con sus valores por defecto
  ('pase', 'siempre', true), igual que antes.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade b4d6f8a1c3e5`: pasa los estados nuevos ('por_decidir' y
  'no_anotado') a 'solo_deuda', deja los perdones como pases (los saldos no cambian) y quita
  las columnas y CHECK nuevos.

Revision ID: d5a7c9e1f3b6
Revises: b4d6f8a1c3e5
Create Date: 2026-12-23 12:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d5a7c9e1f3b6"
down_revision: Union[str, Sequence[str], None] = "b4d6f8a1c3e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CK_PASE_TIPO = "tipo IN ('pase', 'perdon')"
_CK_PARTICIPANTE_ANOTAR = "anotar IN ('siempre', 'preguntar', 'nunca')"
_CK_ANOTACION_ESTADO_VIEJO = "estado IN ('anotado', 'falta_pago', 'sin_cuenta', 'solo_deuda')"
_CK_ANOTACION_ESTADO_NUEVO = (
    "estado IN ('anotado', 'falta_pago', 'sin_cuenta', 'solo_deuda', 'por_decidir', 'no_anotado')"
)


def upgrade() -> None:
    """Agrega tipo de pase, preferencia anotar y estados nuevos sin tocar filas existentes."""
    es_pg = op.get_bind().dialect.name == "postgresql"

    if es_pg:
        op.add_column(
            "pases_division",
            sa.Column("tipo", sa.String(length=10), server_default="pase", nullable=False),
        )
        op.create_check_constraint("ck_pases_division_tipo", "pases_division", _CK_PASE_TIPO)

        op.add_column(
            "participantes_division",
            sa.Column("anotar", sa.String(length=10), server_default="siempre", nullable=False),
        )
        op.create_check_constraint(
            "ck_participantes_division_anotar",
            "participantes_division",
            _CK_PARTICIPANTE_ANOTAR,
        )

        op.add_column(
            "anotaciones_division",
            sa.Column("anotar", sa.Boolean(), server_default=sa.text("true"), nullable=True),
        )
        op.drop_constraint(
            "ck_anotaciones_division_estado", "anotaciones_division", type_="check"
        )
        op.create_check_constraint(
            "ck_anotaciones_division_estado",
            "anotaciones_division",
            _CK_ANOTACION_ESTADO_NUEVO,
        )
    else:
        with op.batch_alter_table("pases_division") as batch_op:
            batch_op.add_column(
                sa.Column("tipo", sa.String(length=10), server_default="pase", nullable=False)
            )
            batch_op.create_check_constraint("ck_pases_division_tipo", _CK_PASE_TIPO)

        with op.batch_alter_table("participantes_division") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "anotar", sa.String(length=10), server_default="siempre", nullable=False
                )
            )
            batch_op.create_check_constraint(
                "ck_participantes_division_anotar", _CK_PARTICIPANTE_ANOTAR
            )

        with op.batch_alter_table("anotaciones_division") as batch_op:
            batch_op.add_column(
                sa.Column("anotar", sa.Boolean(), server_default=sa.text("true"), nullable=True)
            )
            batch_op.drop_constraint("ck_anotaciones_division_estado", type_="check")
            batch_op.create_check_constraint(
                "ck_anotaciones_division_estado", _CK_ANOTACION_ESTADO_NUEVO
            )


def downgrade() -> None:
    """Vuelve exactamente al esquema de b4d6f8a1c3e5."""
    es_pg = op.get_bind().dialect.name == "postgresql"
    # El esquema viejo no conoce los estados nuevos: pasan a solo_deuda; los perdones quedan
    # como pases al sacar la columna tipo, así los saldos no cambian.
    op.execute(
        "UPDATE anotaciones_division SET estado = 'solo_deuda' "
        "WHERE estado IN ('por_decidir', 'no_anotado')"
    )

    if es_pg:
        op.drop_constraint(
            "ck_anotaciones_division_estado", "anotaciones_division", type_="check"
        )
        op.create_check_constraint(
            "ck_anotaciones_division_estado",
            "anotaciones_division",
            _CK_ANOTACION_ESTADO_VIEJO,
        )
        op.drop_column("anotaciones_division", "anotar")

        op.drop_constraint(
            "ck_participantes_division_anotar", "participantes_division", type_="check"
        )
        op.drop_column("participantes_division", "anotar")

        op.drop_constraint("ck_pases_division_tipo", "pases_division", type_="check")
        op.drop_column("pases_division", "tipo")
    else:
        with op.batch_alter_table("anotaciones_division") as batch_op:
            batch_op.drop_constraint("ck_anotaciones_division_estado", type_="check")
            batch_op.create_check_constraint(
                "ck_anotaciones_division_estado", _CK_ANOTACION_ESTADO_VIEJO
            )
            batch_op.drop_column("anotar")

        with op.batch_alter_table("participantes_division") as batch_op:
            batch_op.drop_constraint("ck_participantes_division_anotar", type_="check")
            batch_op.drop_column("anotar")

        with op.batch_alter_table("pases_division") as batch_op:
            batch_op.drop_constraint("ck_pases_division_tipo", type_="check")
            batch_op.drop_column("tipo")
