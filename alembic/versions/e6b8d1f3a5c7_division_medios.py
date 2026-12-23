"""Varios medios de pago y descuentos/recargos en división de gastos (7.14 D2, parte 2).

Qué hace:
- Agrega anotaciones_division.medio (Integer NOT NULL, por defecto 0, CHECK medio >= 0) y
  amplía el índice único parcial uq_anotaciones_division_gasto_participante a
  (gasto_id, participante_id, medio).
- Agrega gastos_division.ajuste_monto, ajuste_participante_id (FK participantes_division) y
  ajuste_compartido con CHECK ck_gastos_division_ajuste, y amplía el tope de
  ck_gastos_division_reintegro a total + COALESCE(ajuste_monto, 0).
- Agrega partes_gasto_division.ajuste (Numeric(14,2) NOT NULL, por defecto 0) con CHECK
  monto + ajuste >= 0 y amplía ck_partes_gasto_division_reintegro a reintegro <= monto + ajuste.

Invariante de datos:
- No modifica ninguna fila existente: las columnas nuevas nacen con sus valores por defecto
  (medio = 0, ajuste = 0, ajuste_* en NULL), igual que antes.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade d5a7c9e1f3b6`: limpia la marca de transacciones cuyas anotaciones
  tienen medio > 0, borra esas anotaciones, recorta cualquier reintegro que supere los topes
  viejos (total y monto) y quita las columnas, CHECK e índices nuevos.

Revision ID: e6b8d1f3a5c7
Revises: d5a7c9e1f3b6
Create Date: 2026-12-23 18:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID

revision: str = "e6b8d1f3a5c7"
down_revision: Union[str, Sequence[str], None] = "d5a7c9e1f3b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CK_ANOTACION_MEDIO = "medio >= 0"
_CK_GASTO_AJUSTE = (
    "(ajuste_monto IS NULL AND ajuste_participante_id IS NULL AND ajuste_compartido IS NULL) OR "
    "(ajuste_monto IS NOT NULL AND ajuste_participante_id IS NOT NULL "
    "AND ajuste_compartido IS NOT NULL AND ajuste_monto <> 0 AND total + ajuste_monto > 0)"
)
_CK_GASTO_REINTEGRO_VIEJO = (
    "(reintegro_monto IS NULL AND reintegro_participante_id IS NULL) OR "
    "(reintegro_monto IS NOT NULL AND reintegro_participante_id IS NOT NULL "
    "AND reintegro_monto > 0 AND reintegro_monto <= total)"
)
_CK_GASTO_REINTEGRO_NUEVO = (
    "(reintegro_monto IS NULL AND reintegro_participante_id IS NULL) OR "
    "(reintegro_monto IS NOT NULL AND reintegro_participante_id IS NOT NULL "
    "AND reintegro_monto > 0 AND reintegro_monto <= total + COALESCE(ajuste_monto, 0))"
)
_CK_PARTE_AJUSTE = "monto + ajuste >= 0"
_CK_PARTE_REINTEGRO_VIEJO = "reintegro >= 0 AND reintegro <= monto"
_CK_PARTE_REINTEGRO_NUEVO = "reintegro >= 0 AND reintegro <= monto + ajuste"


def upgrade() -> None:
    """Agrega medio en anotaciones y descuentos/recargos en gastos y partes sin tocar filas."""
    es_pg = op.get_bind().dialect.name == "postgresql"

    if es_pg:
        op.add_column(
            "anotaciones_division",
            sa.Column("medio", sa.Integer(), server_default="0", nullable=False),
        )
        op.create_check_constraint(
            "ck_anotaciones_division_medio", "anotaciones_division", _CK_ANOTACION_MEDIO
        )
        op.drop_index(
            "uq_anotaciones_division_gasto_participante", table_name="anotaciones_division"
        )
        op.create_index(
            "uq_anotaciones_division_gasto_participante",
            "anotaciones_division",
            ["gasto_id", "participante_id", "medio"],
            unique=True,
            postgresql_where=sa.text("gasto_id IS NOT NULL"),
        )

        op.add_column(
            "gastos_division",
            sa.Column("ajuste_monto", sa.Numeric(precision=14, scale=2), nullable=True),
        )
        op.add_column(
            "gastos_division",
            sa.Column("ajuste_participante_id", PGUUID(as_uuid=True), nullable=True),
        )
        op.add_column(
            "gastos_division",
            sa.Column("ajuste_compartido", sa.Boolean(), nullable=True),
        )
        op.create_foreign_key(
            "fk_gastos_division_ajuste_participante_id",
            "gastos_division",
            "participantes_division",
            ["ajuste_participante_id"],
            ["id"],
        )
        op.create_check_constraint(
            "ck_gastos_division_ajuste", "gastos_division", _CK_GASTO_AJUSTE
        )
        op.drop_constraint("ck_gastos_division_reintegro", "gastos_division", type_="check")
        op.create_check_constraint(
            "ck_gastos_division_reintegro", "gastos_division", _CK_GASTO_REINTEGRO_NUEVO
        )

        op.add_column(
            "partes_gasto_division",
            sa.Column(
                "ajuste",
                sa.Numeric(precision=14, scale=2),
                server_default="0",
                nullable=False,
            ),
        )
        op.create_check_constraint(
            "ck_partes_gasto_division_ajuste", "partes_gasto_division", _CK_PARTE_AJUSTE
        )
        op.drop_constraint(
            "ck_partes_gasto_division_reintegro", "partes_gasto_division", type_="check"
        )
        op.create_check_constraint(
            "ck_partes_gasto_division_reintegro",
            "partes_gasto_division",
            _CK_PARTE_REINTEGRO_NUEVO,
        )
    else:
        op.drop_index(
            "uq_anotaciones_division_gasto_participante", table_name="anotaciones_division"
        )
        with op.batch_alter_table("anotaciones_division") as batch_op:
            batch_op.add_column(
                sa.Column("medio", sa.Integer(), server_default="0", nullable=False)
            )
            batch_op.create_check_constraint(
                "ck_anotaciones_division_medio", _CK_ANOTACION_MEDIO
            )
        op.create_index(
            "uq_anotaciones_division_gasto_participante",
            "anotaciones_division",
            ["gasto_id", "participante_id", "medio"],
            unique=True,
            sqlite_where=sa.text("gasto_id IS NOT NULL"),
        )

        with op.batch_alter_table("gastos_division") as batch_op:
            batch_op.add_column(
                sa.Column("ajuste_monto", sa.Numeric(precision=14, scale=2), nullable=True)
            )
            batch_op.add_column(
                sa.Column("ajuste_participante_id", PGUUID(as_uuid=True), nullable=True)
            )
            batch_op.add_column(
                sa.Column("ajuste_compartido", sa.Boolean(), nullable=True)
            )
            batch_op.create_foreign_key(
                "fk_gastos_division_ajuste_participante_id",
                "participantes_division",
                ["ajuste_participante_id"],
                ["id"],
            )
            batch_op.create_check_constraint("ck_gastos_division_ajuste", _CK_GASTO_AJUSTE)
            batch_op.drop_constraint("ck_gastos_division_reintegro", type_="check")
            batch_op.create_check_constraint(
                "ck_gastos_division_reintegro", _CK_GASTO_REINTEGRO_NUEVO
            )

        with op.batch_alter_table("partes_gasto_division") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "ajuste",
                    sa.Numeric(precision=14, scale=2),
                    server_default="0",
                    nullable=False,
                )
            )
            batch_op.create_check_constraint("ck_partes_gasto_division_ajuste", _CK_PARTE_AJUSTE)
            batch_op.drop_constraint("ck_partes_gasto_division_reintegro", type_="check")
            batch_op.create_check_constraint(
                "ck_partes_gasto_division_reintegro", _CK_PARTE_REINTEGRO_NUEVO
            )


def downgrade() -> None:
    """Vuelve exactamente al esquema de d5a7c9e1f3b6."""
    es_pg = op.get_bind().dialect.name == "postgresql"

    # Antes de borrar anotaciones con medio > 0, soltamos la marca en sus transacciones.
    op.execute(
        "UPDATE transacciones SET anotacion_division_id = NULL "
        "WHERE anotacion_division_id IN ("
        "SELECT id FROM anotaciones_division WHERE medio > 0"
        ")"
    )
    op.execute("DELETE FROM anotaciones_division WHERE medio > 0")
    # Un reintegro que entraba solo por un recargo se recorta a los topes viejos.
    op.execute(
        "UPDATE gastos_division SET reintegro_monto = total "
        "WHERE reintegro_monto IS NOT NULL AND reintegro_monto > total"
    )
    op.execute(
        "UPDATE partes_gasto_division SET reintegro = monto "
        "WHERE reintegro > monto"
    )

    if es_pg:
        op.drop_constraint(
            "ck_partes_gasto_division_reintegro", "partes_gasto_division", type_="check"
        )
        op.create_check_constraint(
            "ck_partes_gasto_division_reintegro",
            "partes_gasto_division",
            _CK_PARTE_REINTEGRO_VIEJO,
        )
        op.drop_constraint(
            "ck_partes_gasto_division_ajuste", "partes_gasto_division", type_="check"
        )
        op.drop_column("partes_gasto_division", "ajuste")

        op.drop_constraint("ck_gastos_division_reintegro", "gastos_division", type_="check")
        op.create_check_constraint(
            "ck_gastos_division_reintegro", "gastos_division", _CK_GASTO_REINTEGRO_VIEJO
        )
        op.drop_constraint("ck_gastos_division_ajuste", "gastos_division", type_="check")
        op.drop_constraint(
            "fk_gastos_division_ajuste_participante_id",
            "gastos_division",
            type_="foreignkey",
        )
        op.drop_column("gastos_division", "ajuste_compartido")
        op.drop_column("gastos_division", "ajuste_participante_id")
        op.drop_column("gastos_division", "ajuste_monto")

        op.drop_index(
            "uq_anotaciones_division_gasto_participante", table_name="anotaciones_division"
        )
        op.drop_constraint(
            "ck_anotaciones_division_medio", "anotaciones_division", type_="check"
        )
        op.drop_column("anotaciones_division", "medio")
        op.create_index(
            "uq_anotaciones_division_gasto_participante",
            "anotaciones_division",
            ["gasto_id", "participante_id"],
            unique=True,
            postgresql_where=sa.text("gasto_id IS NOT NULL"),
        )
    else:
        with op.batch_alter_table("partes_gasto_division") as batch_op:
            batch_op.drop_constraint("ck_partes_gasto_division_reintegro", type_="check")
            batch_op.create_check_constraint(
                "ck_partes_gasto_division_reintegro", _CK_PARTE_REINTEGRO_VIEJO
            )
            batch_op.drop_constraint("ck_partes_gasto_division_ajuste", type_="check")
            batch_op.drop_column("ajuste")

        with op.batch_alter_table("gastos_division") as batch_op:
            batch_op.drop_constraint("ck_gastos_division_reintegro", type_="check")
            batch_op.create_check_constraint(
                "ck_gastos_division_reintegro", _CK_GASTO_REINTEGRO_VIEJO
            )
            batch_op.drop_constraint("ck_gastos_division_ajuste", type_="check")
            batch_op.drop_constraint(
                "fk_gastos_division_ajuste_participante_id", type_="foreignkey"
            )
            batch_op.drop_column("ajuste_compartido")
            batch_op.drop_column("ajuste_participante_id")
            batch_op.drop_column("ajuste_monto")

        op.drop_index(
            "uq_anotaciones_division_gasto_participante", table_name="anotaciones_division"
        )
        with op.batch_alter_table("anotaciones_division") as batch_op:
            batch_op.drop_constraint("ck_anotaciones_division_medio", type_="check")
            batch_op.drop_column("medio")
        op.create_index(
            "uq_anotaciones_division_gasto_participante",
            "anotaciones_division",
            ["gasto_id", "participante_id"],
            unique=True,
            sqlite_where=sa.text("gasto_id IS NOT NULL"),
        )
