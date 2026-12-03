"""Agrega contenedores de cuentas, columnas de cuenta en billeteras y metas_cuentas.

Qué hace:
- Crea los tipos enum origen_contenedor_enum, tipo_cuenta_enum,
  proposito_apartado_enum y modalidad_plazo_fijo_enum.
- Crea la tabla contenedores (con índice por usuario y RLS) y metas_cuentas
  (con índice por meta, unicidad por billetera y RLS).
- Agrega a billeteras las columnas de contenedor, tipo de cuenta, propósito
  de apartado, principal por moneda, orden en contenedor, tope de tasa y
  campos de plazo fijo, junto con sus 4 restricciones CHECK.
- Rellena contenedores y vincula cada cuenta existente mediante el
  planificador puro (app.core.union_cuentas.planificar_contenedores).

Invariante de datos:
- No modifica ningún id, ningún saldo (saldo_actual ni saldo_inicial) ni
  ninguna columna existente de billeteras u otras tablas.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade b8d0f2a4c6e1`: quita las 4 CHECK, índice, FK
  y columnas nuevas de billeteras, borra metas_cuentas y contenedores y
  elimina los 4 tipos enum. Las columnas previas quedan intactas.

Revision ID: a7c3e9b1d5f2
Revises: b8d0f2a4c6e1
Create Date: 2026-12-02 23:35:00.000000
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence, Union
from uuid import uuid4

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.core.union_cuentas import planificar_contenedores

revision: str = "a7c3e9b1d5f2"
down_revision: Union[str, Sequence[str], None] = "b8d0f2a4c6e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_VALORES_ORIGEN = ("migracion", "union_automatica", "alta", "separada")
_VALORES_TIPO_CUENTA = ("dia_a_dia", "apartado", "inversion")
_VALORES_PROPOSITO = ("ahorro", "gastos_mes")
_VALORES_MODALIDAD_PF = ("tradicional", "uva")

_CHECK_INVERSION_TIPO = "es_inversion = (tipo_cuenta = 'inversion')"
_CHECK_PROPOSITO_APARTADO = (
    "(tipo_cuenta = 'apartado') = (proposito_apartado IS NOT NULL)"
)
_CHECK_PLAZO_FIJO = (
    "pf_fecha_vencimiento IS NULL OR ("
    "tipo_cuenta = 'inversion' AND pf_monto IS NOT NULL AND "
    "pf_fecha_constitucion IS NOT NULL AND pf_modalidad IS NOT NULL AND "
    "pf_fecha_vencimiento > pf_fecha_constitucion)"
)
_CHECK_PLAZO_FIJO_CAMPOS = (
    "(pf_monto IS NULL AND pf_fecha_constitucion IS NULL AND "
    "pf_modalidad IS NULL) OR pf_fecha_vencimiento IS NOT NULL"
)

_COLUMNAS_NUEVAS_BILLETERAS = (
    "pf_modalidad",
    "pf_fecha_vencimiento",
    "pf_fecha_constitucion",
    "pf_monto",
    "tope_tasa",
    "orden_en_contenedor",
    "principal_de_moneda",
    "proposito_apartado",
    "tipo_cuenta",
    "contenedor_id",
)


def _parsear_fecha(valor: Any) -> datetime:
    """Convierte fecha_creacion (datetime o texto ISO en SQLite) a datetime UTC."""
    if isinstance(valor, datetime):
        if valor.tzinfo is None:
            return valor.replace(tzinfo=timezone.utc)
        return valor
    if isinstance(valor, str) and valor.strip():
        dt = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    return datetime(2026, 1, 1, tzinfo=timezone.utc)


def _tipo_enum(valores: tuple[str, ...], nombre: str, es_pg: bool) -> sa.types.TypeEngine:
    """Devuelve el tipo enum compatible con Postgres o SQLite."""
    if es_pg:
        return postgresql.ENUM(*valores, name=nombre, create_type=False)
    return sa.Enum(*valores, name=nombre)


def upgrade() -> None:
    """Crea contenedores, metas_cuentas, columnas nuevas de billeteras y migra datos."""
    bind = op.get_bind()
    es_pg = bind.dialect.name == "postgresql"

    # 1. Crear los 4 tipos enum en Postgres
    if es_pg:
        for valores, nombre in (
            (_VALORES_ORIGEN, "origen_contenedor_enum"),
            (_VALORES_TIPO_CUENTA, "tipo_cuenta_enum"),
            (_VALORES_PROPOSITO, "proposito_apartado_enum"),
            (_VALORES_MODALIDAD_PF, "modalidad_plazo_fijo_enum"),
        ):
            postgresql.ENUM(*valores, name=nombre).create(bind, checkfirst=True)

    enum_origen = _tipo_enum(_VALORES_ORIGEN, "origen_contenedor_enum", es_pg)
    enum_tipo = _tipo_enum(_VALORES_TIPO_CUENTA, "tipo_cuenta_enum", es_pg)
    enum_prop = _tipo_enum(_VALORES_PROPOSITO, "proposito_apartado_enum", es_pg)
    enum_pf = _tipo_enum(_VALORES_MODALIDAD_PF, "modalidad_plazo_fijo_enum", es_pg)

    # 2. Crear tabla contenedores
    op.create_table(
        "contenedores",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("usuario_id", sa.UUID(), nullable=False),
        sa.Column("nombre", sa.String(length=100), nullable=False),
        sa.Column("entidad_id", sa.String(length=50), nullable=True),
        sa.Column(
            "es_efectivo",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "orden",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("origen", enum_origen, nullable=False),
        sa.Column(
            "aviso_union_pendiente",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["usuario_id"], ["usuarios.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_contenedores_usuario_id", "contenedores", ["usuario_id"], unique=False
    )
    if es_pg:
        op.execute("ALTER TABLE public.contenedores ENABLE ROW LEVEL SECURITY")

    # 3. Agregar columnas nuevas en billeteras (contenedor_id todavía NULL)
    op.add_column("billeteras", sa.Column("contenedor_id", sa.UUID(), nullable=True))
    op.add_column(
        "billeteras",
        sa.Column(
            "tipo_cuenta",
            enum_tipo,
            nullable=False,
            server_default="dia_a_dia",
        ),
    )
    op.add_column(
        "billeteras", sa.Column("proposito_apartado", enum_prop, nullable=True)
    )
    op.add_column(
        "billeteras",
        sa.Column(
            "principal_de_moneda",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "billeteras",
        sa.Column(
            "orden_en_contenedor",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "billeteras", sa.Column("tope_tasa", sa.Numeric(15, 2), nullable=True)
    )
    op.add_column(
        "billeteras", sa.Column("pf_monto", sa.Numeric(15, 2), nullable=True)
    )
    op.add_column(
        "billeteras", sa.Column("pf_fecha_constitucion", sa.Date(), nullable=True)
    )
    op.add_column(
        "billeteras", sa.Column("pf_fecha_vencimiento", sa.Date(), nullable=True)
    )
    op.add_column(
        "billeteras", sa.Column("pf_modalidad", enum_pf, nullable=True)
    )

    # 4. Crear tabla metas_cuentas
    op.create_table(
        "metas_cuentas",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("meta_id", sa.UUID(), nullable=False),
        sa.Column("billetera_id", sa.UUID(), nullable=False),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["meta_id"], ["metas.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["billetera_id"], ["billeteras.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("billetera_id", name="uq_metas_cuentas_billetera_id"),
    )
    op.create_index(
        "ix_metas_cuentas_meta_id", "metas_cuentas", ["meta_id"], unique=False
    )
    if es_pg:
        op.execute("ALTER TABLE public.metas_cuentas ENABLE ROW LEVEL SECURITY")

    # 5. Relleno de contenedores y vinculación de cuentas existentes
    filas = bind.execute(
        sa.text(
            "SELECT id, usuario_id, nombre, moneda, estado, "
            "es_efectivo, es_inversion, es_principal, entidad_id, fecha_creacion "
            "FROM billeteras"
        )
    ).mappings().all()

    cuentas = [
        {
            "id": f["id"],
            "usuario_id": f["usuario_id"],
            "nombre": f["nombre"],
            "moneda": f["moneda"],
            "estado": f["estado"],
            "es_efectivo": bool(f["es_efectivo"]),
            "es_inversion": bool(f["es_inversion"]),
            "es_principal": bool(f["es_principal"]),
            "entidad_id": f["entidad_id"],
            "fecha_creacion": _parsear_fecha(f["fecha_creacion"]),
        }
        for f in filas
    ]

    plan = planificar_contenedores(cuentas)

    ins_cont = sa.text(
        "INSERT INTO contenedores ("
        "id, usuario_id, nombre, entidad_id, es_efectivo, orden, "
        "origen, aviso_union_pendiente, fecha_creacion"
        ") VALUES ("
        ":id, :usuario_id, :nombre, :entidad_id, :es_efectivo, :orden, "
        ":origen, :aviso_union_pendiente, :fecha_creacion"
        ")"
    )
    upd_bill = sa.text(
        "UPDATE billeteras SET "
        "contenedor_id = :contenedor_id, "
        "tipo_cuenta = :tipo_cuenta, "
        "orden_en_contenedor = :orden_en_contenedor, "
        "principal_de_moneda = :principal_de_moneda "
        "WHERE id = :id"
    )

    for cont in plan:
        cont_id = uuid4() if es_pg else str(uuid4())
        fecha_cont = cont["fecha_creacion"]
        if not es_pg and isinstance(fecha_cont, datetime):
            fecha_cont = fecha_cont.isoformat()
        bind.execute(
            ins_cont,
            {
                "id": cont_id,
                "usuario_id": cont["usuario_id"],
                "nombre": cont["nombre"],
                "entidad_id": cont["entidad_id"],
                "es_efectivo": bool(cont["es_efectivo"]),
                "orden": int(cont["orden"]),
                "origen": cont["origen"],
                "aviso_union_pendiente": bool(cont["aviso_union_pendiente"]),
                "fecha_creacion": fecha_cont,
            },
        )
        for cta in cont["cuentas"]:
            bind.execute(
                upd_bill,
                {
                    "contenedor_id": cont_id,
                    "tipo_cuenta": cta["tipo_cuenta"],
                    "orden_en_contenedor": int(cta["orden_en_contenedor"]),
                    "principal_de_moneda": bool(cta["principal_de_moneda"]),
                    "id": cta["id"],
                },
            )

    # 6. Fijar contenedor_id NOT NULL, FK, índice y las 4 CHECK en billeteras
    if es_pg:
        op.alter_column(
            "billeteras",
            "contenedor_id",
            existing_type=sa.UUID(),
            nullable=False,
        )
        op.create_foreign_key(
            "fk_billeteras_contenedor_id",
            "billeteras",
            "contenedores",
            ["contenedor_id"],
            ["id"],
        )
        op.create_index(
            "ix_billeteras_contenedor_id",
            "billeteras",
            ["contenedor_id"],
            unique=False,
        )
        op.create_check_constraint(
            "ck_billeteras_inversion_tipo",
            "billeteras",
            _CHECK_INVERSION_TIPO,
        )
        op.create_check_constraint(
            "ck_billeteras_proposito_apartado",
            "billeteras",
            _CHECK_PROPOSITO_APARTADO,
        )
        op.create_check_constraint(
            "ck_billeteras_plazo_fijo",
            "billeteras",
            _CHECK_PLAZO_FIJO,
        )
        op.create_check_constraint(
            "ck_billeteras_plazo_fijo_campos",
            "billeteras",
            _CHECK_PLAZO_FIJO_CAMPOS,
        )
    else:
        with op.batch_alter_table("billeteras") as batch_op:
            batch_op.alter_column(
                "contenedor_id",
                existing_type=sa.UUID(),
                nullable=False,
            )
            batch_op.create_foreign_key(
                "fk_billeteras_contenedor_id",
                "contenedores",
                ["contenedor_id"],
                ["id"],
            )
            batch_op.create_check_constraint(
                "ck_billeteras_inversion_tipo", _CHECK_INVERSION_TIPO
            )
            batch_op.create_check_constraint(
                "ck_billeteras_proposito_apartado", _CHECK_PROPOSITO_APARTADO
            )
            batch_op.create_check_constraint(
                "ck_billeteras_plazo_fijo", _CHECK_PLAZO_FIJO
            )
            batch_op.create_check_constraint(
                "ck_billeteras_plazo_fijo_campos", _CHECK_PLAZO_FIJO_CAMPOS
            )
        op.create_index(
            "ix_billeteras_contenedor_id",
            "billeteras",
            ["contenedor_id"],
            unique=False,
        )


def downgrade() -> None:
    """Revierte las columnas nuevas de billeteras, metas_cuentas, contenedores y enums."""
    bind = op.get_bind()
    es_pg = bind.dialect.name == "postgresql"

    if es_pg:
        op.drop_constraint(
            "ck_billeteras_plazo_fijo_campos", "billeteras", type_="check"
        )
        op.drop_constraint(
            "ck_billeteras_plazo_fijo", "billeteras", type_="check"
        )
        op.drop_constraint(
            "ck_billeteras_proposito_apartado", "billeteras", type_="check"
        )
        op.drop_constraint(
            "ck_billeteras_inversion_tipo", "billeteras", type_="check"
        )
        op.drop_index("ix_billeteras_contenedor_id", table_name="billeteras")
        op.drop_constraint(
            "fk_billeteras_contenedor_id", "billeteras", type_="foreignkey"
        )
        for col in _COLUMNAS_NUEVAS_BILLETERAS:
            op.drop_column("billeteras", col)
    else:
        op.drop_index("ix_billeteras_contenedor_id", table_name="billeteras")
        with op.batch_alter_table("billeteras") as batch_op:
            batch_op.drop_constraint(
                "ck_billeteras_plazo_fijo_campos", type_="check"
            )
            batch_op.drop_constraint("ck_billeteras_plazo_fijo", type_="check")
            batch_op.drop_constraint(
                "ck_billeteras_proposito_apartado", type_="check"
            )
            batch_op.drop_constraint(
                "ck_billeteras_inversion_tipo", type_="check"
            )
            batch_op.drop_constraint(
                "fk_billeteras_contenedor_id", type_="foreignkey"
            )
            for col in _COLUMNAS_NUEVAS_BILLETERAS:
                batch_op.drop_column(col)

    op.drop_index("ix_metas_cuentas_meta_id", table_name="metas_cuentas")
    op.drop_table("metas_cuentas")

    op.drop_index("ix_contenedores_usuario_id", table_name="contenedores")
    op.drop_table("contenedores")

    if es_pg:
        for nombre in (
            "modalidad_plazo_fijo_enum",
            "proposito_apartado_enum",
            "tipo_cuenta_enum",
            "origen_contenedor_enum",
        ):
            postgresql.ENUM(name=nombre).drop(bind, checkfirst=True)
