"""Vincula la división de gastos con las finanzas propias de cada persona (7.14 D2).

Qué hace:
- Crea anotaciones_division (una fila por gasto o pase y participante con cuenta) con sus CHECK,
  índices únicos parciales y RLS.
- Agrega transacciones.anotacion_division_id (FK a anotaciones_division SET NULL, índice parcial).
- Agrega deudas.grupo_division_id (FK a grupos_division SET NULL, índice único parcial por
  usuario, grupo y moneda).
- Agrega gastos_division.reintegro_monto y reintegro_participante_id con su CHECK, y
  partes_gasto_division.reintegro (en 0) con el suyo: el reintegro repartido entre todos.
- Amplía el CHECK de grupos_division.estado sumando 'borrado' y agrega fecha_borrado.

Invariante de datos:
- No modifica ninguna fila existente: las columnas nuevas nacen en NULL (o en 0) y la tabla nueva,
  vacía.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade a9c1e3f5b7d2`: quita las columnas, índices y constraints nuevos y
  borra anotaciones_division.

Revision ID: b4d6f8a1c3e5
Revises: a9c1e3f5b7d2
Create Date: 2026-12-23 00:15:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "b4d6f8a1c3e5"
down_revision: Union[str, Sequence[str], None] = "a9c1e3f5b7d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CK_GASTO_REINTEGRO = (
    "(reintegro_monto IS NULL AND reintegro_participante_id IS NULL) OR "
    "(reintegro_monto IS NOT NULL AND reintegro_participante_id IS NOT NULL "
    "AND reintegro_monto > 0 AND reintegro_monto <= total)"
)
_CK_PARTE_REINTEGRO = "reintegro >= 0 AND reintegro <= monto"


def upgrade() -> None:
    """Crea anotaciones_division y agrega columnas, índices y CHECK nuevos sin tocar filas."""
    es_pg = op.get_bind().dialect.name == "postgresql"
    json = postgresql.JSONB() if es_pg else sa.JSON()

    op.create_table(
        "anotaciones_division",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grupo_id", sa.UUID(), nullable=False),
        sa.Column("participante_id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("gasto_id", sa.UUID(), nullable=True),
        sa.Column("pase_id", sa.UUID(), nullable=True),
        sa.Column("transaccion_id", sa.UUID(), nullable=True),
        sa.Column(
            "transaccion_creada", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("movimiento_deuda_id", sa.UUID(), nullable=True),
        sa.Column("cuenta_id", sa.UUID(), nullable=True),
        sa.Column("estado", sa.String(length=12), nullable=False),
        sa.Column("datos_pago", json, nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(gasto_id IS NOT NULL AND pase_id IS NULL) OR "
            "(gasto_id IS NULL AND pase_id IS NOT NULL)",
            name="ck_anotaciones_division_origen",
        ),
        sa.CheckConstraint(
            "estado IN ('anotado', 'falta_pago', 'sin_cuenta', 'solo_deuda')",
            name="ck_anotaciones_division_estado",
        ),
        sa.ForeignKeyConstraint(["grupo_id"], ["grupos_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["participante_id"], ["participantes_division.id"]),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"]),
        sa.ForeignKeyConstraint(["gasto_id"], ["gastos_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["pase_id"], ["pases_division.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["transaccion_id"], ["transacciones.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["movimiento_deuda_id"], ["movimientos_deuda.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["cuenta_id"], ["billeteras.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_anotaciones_division_gasto_participante",
        "anotaciones_division",
        ["gasto_id", "participante_id"],
        unique=True,
        postgresql_where=sa.text("gasto_id IS NOT NULL"),
        sqlite_where=sa.text("gasto_id IS NOT NULL"),
    )
    op.create_index(
        "uq_anotaciones_division_pase_participante",
        "anotaciones_division",
        ["pase_id", "participante_id"],
        unique=True,
        postgresql_where=sa.text("pase_id IS NOT NULL"),
        sqlite_where=sa.text("pase_id IS NOT NULL"),
    )
    op.create_index("ix_anotaciones_division_grupo_id", "anotaciones_division", ["grupo_id"])
    op.create_index("ix_anotaciones_division_usuario_id", "anotaciones_division", ["usuario_id"])
    op.create_index(
        "ix_anotaciones_division_transaccion_id",
        "anotaciones_division",
        ["transaccion_id"],
        postgresql_where=sa.text("transaccion_id IS NOT NULL"),
        sqlite_where=sa.text("transaccion_id IS NOT NULL"),
    )

    if es_pg:
        op.execute("ALTER TABLE public.anotaciones_division ENABLE ROW LEVEL SECURITY")

        op.add_column("transacciones", sa.Column("anotacion_division_id", sa.UUID(), nullable=True))
        op.create_foreign_key(
            "fk_transacciones_anotacion_division_id",
            "transacciones",
            "anotaciones_division",
            ["anotacion_division_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(
            "ix_transacciones_anotacion_division_id",
            "transacciones",
            ["anotacion_division_id"],
            postgresql_where=sa.text("anotacion_division_id IS NOT NULL"),
        )

        op.add_column("deudas", sa.Column("grupo_division_id", sa.UUID(), nullable=True))
        op.create_foreign_key(
            "fk_deudas_grupo_division_id",
            "deudas",
            "grupos_division",
            ["grupo_division_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(
            "uq_deudas_grupo_division",
            "deudas",
            ["usuario_id", "grupo_division_id", "moneda"],
            unique=True,
            postgresql_where=sa.text("grupo_division_id IS NOT NULL"),
        )

        op.add_column(
            "gastos_division", sa.Column("reintegro_monto", sa.Numeric(14, 2), nullable=True)
        )
        op.add_column(
            "gastos_division", sa.Column("reintegro_participante_id", sa.UUID(), nullable=True)
        )
        op.create_foreign_key(
            "fk_gastos_division_reintegro_participante_id",
            "gastos_division",
            "participantes_division",
            ["reintegro_participante_id"],
            ["id"],
        )
        op.create_check_constraint(
            "ck_gastos_division_reintegro", "gastos_division", _CK_GASTO_REINTEGRO
        )
        op.add_column(
            "partes_gasto_division",
            sa.Column("reintegro", sa.Numeric(14, 2), server_default="0", nullable=False),
        )
        op.create_check_constraint(
            "ck_partes_gasto_division_reintegro", "partes_gasto_division", _CK_PARTE_REINTEGRO
        )

        op.add_column(
            "grupos_division", sa.Column("fecha_borrado", sa.DateTime(timezone=True), nullable=True)
        )
        op.drop_constraint("ck_grupos_division_estado", "grupos_division", type_="check")
        op.create_check_constraint(
            "ck_grupos_division_estado",
            "grupos_division",
            "estado IN ('activo', 'archivado', 'borrado')",
        )
    else:
        with op.batch_alter_table("transacciones") as batch_op:
            batch_op.add_column(sa.Column("anotacion_division_id", sa.UUID(), nullable=True))
            batch_op.create_foreign_key(
                "fk_transacciones_anotacion_division_id",
                "anotaciones_division",
                ["anotacion_division_id"],
                ["id"],
                ondelete="SET NULL",
            )
            batch_op.create_index(
                "ix_transacciones_anotacion_division_id",
                ["anotacion_division_id"],
                sqlite_where=sa.text("anotacion_division_id IS NOT NULL"),
            )

        with op.batch_alter_table("deudas") as batch_op:
            batch_op.add_column(sa.Column("grupo_division_id", sa.UUID(), nullable=True))
            batch_op.create_foreign_key(
                "fk_deudas_grupo_division_id",
                "grupos_division",
                ["grupo_division_id"],
                ["id"],
                ondelete="SET NULL",
            )
            batch_op.create_index(
                "uq_deudas_grupo_division",
                ["usuario_id", "grupo_division_id", "moneda"],
                unique=True,
                sqlite_where=sa.text("grupo_division_id IS NOT NULL"),
            )

        with op.batch_alter_table("gastos_division") as batch_op:
            batch_op.add_column(sa.Column("reintegro_monto", sa.Numeric(14, 2), nullable=True))
            batch_op.add_column(sa.Column("reintegro_participante_id", sa.UUID(), nullable=True))
            batch_op.create_foreign_key(
                "fk_gastos_division_reintegro_participante_id",
                "participantes_division",
                ["reintegro_participante_id"],
                ["id"],
            )
            batch_op.create_check_constraint("ck_gastos_division_reintegro", _CK_GASTO_REINTEGRO)

        with op.batch_alter_table("partes_gasto_division") as batch_op:
            batch_op.add_column(
                sa.Column("reintegro", sa.Numeric(14, 2), server_default="0", nullable=False)
            )
            batch_op.create_check_constraint(
                "ck_partes_gasto_division_reintegro", _CK_PARTE_REINTEGRO
            )

        with op.batch_alter_table("grupos_division") as batch_op:
            batch_op.add_column(
                sa.Column("fecha_borrado", sa.DateTime(timezone=True), nullable=True)
            )
            batch_op.drop_constraint("ck_grupos_division_estado", type_="check")
            batch_op.create_check_constraint(
                "ck_grupos_division_estado",
                "estado IN ('activo', 'archivado', 'borrado')",
            )


def downgrade() -> None:
    """Vuelve exactamente al esquema de a9c1e3f5b7d2."""
    es_pg = op.get_bind().dialect.name == "postgresql"
    # El esquema viejo no conoce los grupos borrados: quedan archivados.
    op.execute("UPDATE grupos_division SET estado = 'archivado' WHERE estado = 'borrado'")

    if es_pg:
        op.drop_constraint("ck_grupos_division_estado", "grupos_division", type_="check")
        op.create_check_constraint(
            "ck_grupos_division_estado",
            "grupos_division",
            "estado IN ('activo', 'archivado')",
        )
        op.drop_column("grupos_division", "fecha_borrado")

        op.drop_constraint(
            "ck_partes_gasto_division_reintegro", "partes_gasto_division", type_="check"
        )
        op.drop_column("partes_gasto_division", "reintegro")
        op.drop_constraint("ck_gastos_division_reintegro", "gastos_division", type_="check")
        op.drop_constraint(
            "fk_gastos_division_reintegro_participante_id", "gastos_division", type_="foreignkey"
        )
        op.drop_column("gastos_division", "reintegro_participante_id")
        op.drop_column("gastos_division", "reintegro_monto")

        op.drop_index("uq_deudas_grupo_division", table_name="deudas")
        op.drop_constraint("fk_deudas_grupo_division_id", "deudas", type_="foreignkey")
        op.drop_column("deudas", "grupo_division_id")

        op.drop_index("ix_transacciones_anotacion_division_id", table_name="transacciones")
        op.drop_constraint(
            "fk_transacciones_anotacion_division_id", "transacciones", type_="foreignkey"
        )
        op.drop_column("transacciones", "anotacion_division_id")
    else:
        with op.batch_alter_table("grupos_division") as batch_op:
            batch_op.drop_constraint("ck_grupos_division_estado", type_="check")
            batch_op.create_check_constraint(
                "ck_grupos_division_estado",
                "estado IN ('activo', 'archivado')",
            )
            batch_op.drop_column("fecha_borrado")

        with op.batch_alter_table("partes_gasto_division") as batch_op:
            batch_op.drop_constraint("ck_partes_gasto_division_reintegro", type_="check")
            batch_op.drop_column("reintegro")

        with op.batch_alter_table("gastos_division") as batch_op:
            batch_op.drop_constraint("ck_gastos_division_reintegro", type_="check")
            batch_op.drop_constraint(
                "fk_gastos_division_reintegro_participante_id", type_="foreignkey"
            )
            batch_op.drop_column("reintegro_participante_id")
            batch_op.drop_column("reintegro_monto")

        with op.batch_alter_table("deudas") as batch_op:
            batch_op.drop_index("uq_deudas_grupo_division")
            batch_op.drop_constraint("fk_deudas_grupo_division_id", type_="foreignkey")
            batch_op.drop_column("grupo_division_id")

        with op.batch_alter_table("transacciones") as batch_op:
            batch_op.drop_index("ix_transacciones_anotacion_division_id")
            batch_op.drop_constraint(
                "fk_transacciones_anotacion_division_id", type_="foreignkey"
            )
            batch_op.drop_column("anotacion_division_id")

    op.drop_table("anotaciones_division")
