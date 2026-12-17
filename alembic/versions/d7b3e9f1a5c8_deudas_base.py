"""Crea deudas y movimientos_deuda y vincula transacciones con su deuda (7.1 T0).

Qué hace:
- Crea los tipos enum sentido_deuda_enum, tipo_deuda_enum, estado_deuda_enum,
  origen_tasa_deuda_enum y tipo_movimiento_deuda_enum.
- Crea la tabla deudas (con sus CHECK, índice por usuario y estado, una sola deuda activa
  por persona, lado y moneda, y RLS) y movimientos_deuda (con sus CHECK, índices y RLS).
- Agrega a transacciones movimiento_deuda_id (FK a movimientos_deuda) y rol_deuda, con su
  índice parcial y 2 CHECK (vínculo y rol van juntos; el rol va con el tipo).

Invariante de datos:
- No modifica ningún saldo, ninguna fila ni ninguna columna existente. Las columnas nuevas de
  transacciones quedan en NULL en todas las filas.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade f3a5c7e9b1d4`: quita las 2 CHECK, el índice, la FK y las 2
  columnas de transacciones, borra movimientos_deuda y deudas y elimina los 5 tipos enum.

Revision ID: d7b3e9f1a5c8
Revises: f3a5c7e9b1d4
Create Date: 2026-12-16 23:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "d7b3e9f1a5c8"
down_revision: Union[str, Sequence[str], None] = "f3a5c7e9b1d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ENUMS = (
    (("debes", "te_deben"), "sentido_deuda_enum"),
    (("prestamo", "persona", "adelanto_sueldo", "descubierto"), "tipo_deuda_enum"),
    (("activa", "saldada", "perdonada"), "estado_deuda_enum"),
    (("estimada", "deducida", "sin_costo"), "origen_tasa_deuda_enum"),
    (("alta", "pago", "perdon"), "tipo_movimiento_deuda_enum"),
)

_CHECK_ROL = (
    "(movimiento_deuda_id IS NULL AND rol_deuda IS NULL) OR (movimiento_deuda_id IS NOT NULL "
    "AND rol_deuda IS NOT NULL AND rol_deuda IN ('pedido', 'devuelto', 'prestado', 'cobrado', "
    "'costo', 'perdon'))"
)
_CHECK_ROL_TIPO = (
    "rol_deuda IS NULL OR rol_deuda = 'perdon' OR (rol_deuda IN ('pedido', 'cobrado') "
    "AND tipo = 'ingreso') OR (rol_deuda IN ('devuelto', 'prestado', 'costo') AND tipo = 'egreso')"
)
_DONDE_PERSONA_ACTIVA = "tipo = 'persona' AND estado = 'activa'"


def _tipo_enum(valores: tuple[str, ...], nombre: str, es_pg: bool) -> sa.types.TypeEngine:
    """Devuelve el tipo enum compatible con Postgres o SQLite."""
    if es_pg:
        return postgresql.ENUM(*valores, name=nombre, create_type=False)
    return sa.Enum(*valores, name=nombre)


def upgrade() -> None:
    """Crea las tablas de deudas y las columnas nuevas de transacciones."""
    bind = op.get_bind()
    es_pg = bind.dialect.name == "postgresql"

    # 1. Tipos enum nuevos (moneda_enum ya existe)
    if es_pg:
        for valores, nombre in _ENUMS:
            postgresql.ENUM(*valores, name=nombre).create(bind, checkfirst=True)
    tipos = {nombre: _tipo_enum(valores, nombre, es_pg) for valores, nombre in _ENUMS}
    moneda = (
        postgresql.ENUM("ARS", "USD", name="moneda_enum", create_type=False)
        if es_pg
        else sa.Enum("ARS", "USD", name="moneda_enum")
    )

    # 2. Tabla deudas
    op.create_table(
        "deudas",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("sentido", tipos["sentido_deuda_enum"], nullable=False),
        sa.Column("tipo", tipos["tipo_deuda_enum"], nullable=False),
        sa.Column(
            "estado", tipos["estado_deuda_enum"], nullable=False, server_default="activa"
        ),
        sa.Column("nombre", sa.String(length=120), nullable=False),
        sa.Column("clave_persona", sa.String(length=120), nullable=True),
        sa.Column("entidad_id", sa.String(length=40), nullable=True),
        sa.Column("moneda", moneda, nullable=False),
        sa.Column("billetera_id", sa.UUID(), nullable=True),
        sa.Column("capital", sa.Numeric(15, 2), nullable=True),
        sa.Column("cantidad_cuotas", sa.Integer(), nullable=True),
        sa.Column("tna", sa.Numeric(8, 4), nullable=True),
        sa.Column("origen_tasa", tipos["origen_tasa_deuda_enum"], nullable=True),
        sa.Column("cuota_informada", sa.Numeric(15, 2), nullable=True),
        sa.Column("fecha_primer_vencimiento", sa.Date(), nullable=True),
        sa.Column("fecha_acordada", sa.Date(), nullable=True),
        sa.Column("fecha_inicio", sa.Date(), nullable=False),
        sa.Column("fecha_cierre", sa.Date(), nullable=True),
        sa.Column("nota", sa.String(length=300), nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "sentido = 'debes' OR tipo = 'persona'", name="ck_deudas_te_deben_solo_persona"
        ),
        sa.CheckConstraint("capital IS NULL OR capital > 0", name="ck_deudas_capital_positivo"),
        sa.CheckConstraint(
            "cantidad_cuotas IS NULL OR cantidad_cuotas > 0", name="ck_deudas_cuotas_positivas"
        ),
        sa.CheckConstraint("tna IS NULL OR tna >= 0", name="ck_deudas_tna_no_negativa"),
        sa.CheckConstraint(
            "cuota_informada IS NULL OR cuota_informada > 0",
            name="ck_deudas_cuota_informada_positiva",
        ),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"]),
        sa.ForeignKeyConstraint(["billetera_id"], ["billeteras.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_deudas_usuario_estado", "deudas", ["usuario_id", "estado"])
    op.create_index(
        "uq_deudas_persona_activa",
        "deudas",
        ["usuario_id", "sentido", "moneda", "clave_persona"],
        unique=True,
        postgresql_where=sa.text(_DONDE_PERSONA_ACTIVA),
        sqlite_where=sa.text(_DONDE_PERSONA_ACTIVA),
    )

    # 3. Tabla movimientos_deuda
    op.create_table(
        "movimientos_deuda",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("deuda_id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("tipo", tipos["tipo_movimiento_deuda_enum"], nullable=False),
        sa.Column("monto_capital", sa.Numeric(15, 2), nullable=False, server_default="0"),
        sa.Column("monto_costo", sa.Numeric(15, 2), nullable=False, server_default="0"),
        sa.Column("numero_cuota", sa.Integer(), nullable=True),
        sa.Column("fecha", sa.Date(), nullable=False),
        sa.Column("nota", sa.String(length=300), nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "monto_capital >= 0", name="ck_movimientos_deuda_capital_no_negativo"
        ),
        sa.CheckConstraint("monto_costo >= 0", name="ck_movimientos_deuda_costo_no_negativo"),
        sa.CheckConstraint(
            "monto_capital > 0 OR monto_costo > 0", name="ck_movimientos_deuda_con_monto"
        ),
        sa.CheckConstraint(
            "tipo = 'pago' OR monto_costo = 0", name="ck_movimientos_deuda_costo_solo_en_pago"
        ),
        sa.CheckConstraint(
            "numero_cuota IS NULL OR numero_cuota > 0", name="ck_movimientos_deuda_numero_cuota"
        ),
        sa.ForeignKeyConstraint(["deuda_id"], ["deudas.id"]),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_movimientos_deuda_deuda_fecha", "movimientos_deuda", ["deuda_id", "fecha"]
    )
    op.create_index("ix_movimientos_deuda_usuario_id", "movimientos_deuda", ["usuario_id"])
    if es_pg:
        op.execute("ALTER TABLE public.deudas ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE public.movimientos_deuda ENABLE ROW LEVEL SECURITY")

    # 4. Columnas nuevas en transacciones (todas quedan en NULL)
    with op.batch_alter_table("transacciones") as batch:
        batch.add_column(sa.Column("movimiento_deuda_id", sa.UUID(), nullable=True))
        batch.add_column(sa.Column("rol_deuda", sa.String(length=12), nullable=True))
        batch.create_foreign_key(
            "fk_transacciones_movimiento_deuda_id",
            "movimientos_deuda",
            ["movimiento_deuda_id"],
            ["id"],
        )
        batch.create_check_constraint("ck_transacciones_rol_deuda", _CHECK_ROL)
        batch.create_check_constraint("ck_transacciones_rol_deuda_tipo", _CHECK_ROL_TIPO)
    op.create_index(
        "ix_transacciones_movimiento_deuda_id",
        "transacciones",
        ["movimiento_deuda_id"],
        postgresql_where=sa.text("movimiento_deuda_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Saca las columnas de transacciones, las dos tablas y los 5 tipos enum."""
    bind = op.get_bind()
    es_pg = bind.dialect.name == "postgresql"

    op.drop_index(
        "ix_transacciones_movimiento_deuda_id",
        table_name="transacciones",
        postgresql_where=sa.text("movimiento_deuda_id IS NOT NULL"),
    )
    with op.batch_alter_table("transacciones") as batch:
        batch.drop_constraint("ck_transacciones_rol_deuda_tipo", type_="check")
        batch.drop_constraint("ck_transacciones_rol_deuda", type_="check")
        batch.drop_constraint("fk_transacciones_movimiento_deuda_id", type_="foreignkey")
        batch.drop_column("rol_deuda")
        batch.drop_column("movimiento_deuda_id")

    op.drop_index("ix_movimientos_deuda_usuario_id", table_name="movimientos_deuda")
    op.drop_index("ix_movimientos_deuda_deuda_fecha", table_name="movimientos_deuda")
    op.drop_table("movimientos_deuda")
    op.drop_index(
        "uq_deudas_persona_activa",
        table_name="deudas",
        postgresql_where=sa.text(_DONDE_PERSONA_ACTIVA),
        sqlite_where=sa.text(_DONDE_PERSONA_ACTIVA),
    )
    op.drop_index("ix_deudas_usuario_estado", table_name="deudas")
    op.drop_table("deudas")

    if es_pg:
        for _valores, nombre in reversed(_ENUMS):
            sa.Enum(name=nombre).drop(bind, checkfirst=True)
