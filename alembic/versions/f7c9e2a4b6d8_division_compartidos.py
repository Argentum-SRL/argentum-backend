"""Grupos compartidos, dudas, avisos y sesiones de invitado en división (7.14 D3).

Qué hace:
- Agrega el valor GRUPO_DIVISION al enum tipo_notificacion_sa_enum (PostgreSQL).
- Crea sesiones_invitado_division (con CHECK rol carga|mira y rol 'carga' pide participante_id,
  índices uq_sesiones_invitado_division_token, grupo_id y participante_id) y
  claves_invitado_division (con índice único (sesion_id, clave)), ambas con RLS en PostgreSQL.
- Agrega gastos_division.duda_por_id (FK participantes_division), duda_motivo (con CHECK
  ck_gastos_division_duda: (estado = 'en_duda') = (duda_por_id IS NOT NULL) y sin motivo si no
  hay duda_por_id) y falta_aprobar (Boolean NOT NULL, por defecto false). Si hubiera algún gasto
  en_duda sin persona, completa duda_por_id = cargado_por_id.
- Agrega participantes_division.avisos ('todos', 'mios' o 'nunca', por defecto 'todos') con CHECK.
- Agrega grupos_division.editan ('todos' o 'propios', por defecto 'todos') y resuelven ('dueno' o
  'partes', por defecto 'dueno'), con CHECK.
- Agrega anotaciones_division.congelada (Boolean NOT NULL, por defecto false).
- Agrega configuracion_notificaciones.grupos_activo (Boolean NOT NULL, por defecto true): el
  interruptor de Perfil > Notificaciones para los avisos de todos los grupos.
- Suma usuario_id a los dos índices únicos de anotaciones_division: si el dueño libera un nombre
  y lo toma otra cuenta, lo de la cuenta anterior queda congelado y no choca.

Invariante de datos:
- No modifica filas existentes, salvo completar duda_por_id si existiera un gasto en_duda sin
  persona; las demás columnas nuevas nacen con sus valores por defecto.

Cómo se vuelve atrás:
- Ejecutar `alembic downgrade e6b8d1f3a5c7`: borra notificaciones GRUPO_DIVISION, quita
  grupos_activo, editan, resuelven, congelada, avisos, falta_aprobar, duda_por_id y duda_motivo, y elimina claves_invitado_division y
  sesiones_invitado_division. En PostgreSQL el valor GRUPO_DIVISION queda en el enum sin uso.

Revision ID: f7c9e2a4b6d8
Revises: e6b8d1f3a5c7
Create Date: 2026-12-23 20:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID

revision: str = "f7c9e2a4b6d8"
down_revision: Union[str, Sequence[str], None] = "e6b8d1f3a5c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CK_SESION_ROL = "rol IN ('carga', 'mira')"
_CK_SESION_PARTICIPANTE = "rol <> 'carga' OR participante_id IS NOT NULL"
_CK_GASTO_DUDA = (
    "((estado = 'en_duda') = (duda_por_id IS NOT NULL)) "
    "AND (duda_por_id IS NOT NULL OR duda_motivo IS NULL)"
)
_CK_PARTICIPANTE_AVISOS = "avisos IN ('todos', 'mios', 'nunca')"


_COLUMNAS_GRUPO = (
    ("editan", "todos", "ck_grupos_division_editan", "editan IN ('todos', 'propios')"),
    ("resuelven", "dueno", "ck_grupos_division_resuelven", "resuelven IN ('dueno', 'partes')"),
)
_INDICES_ANOTACIONES = (
    (
        "uq_anotaciones_division_gasto_participante",
        ["gasto_id", "participante_id", "medio"],
        ["gasto_id", "participante_id", "usuario_id", "medio"],
        "gasto_id IS NOT NULL",
    ),
    (
        "uq_anotaciones_division_pase_participante",
        ["pase_id", "participante_id"],
        ["pase_id", "participante_id", "usuario_id"],
        "pase_id IS NOT NULL",
    ),
)


def _rehacer_indices(con_usuario: bool) -> None:
    for nombre, antes, despues, donde in _INDICES_ANOTACIONES:
        op.drop_index(nombre, table_name="anotaciones_division")
        op.create_index(
            nombre,
            "anotaciones_division",
            despues if con_usuario else antes,
            unique=True,
            postgresql_where=sa.text(donde),
            sqlite_where=sa.text(donde),
        )


def upgrade() -> None:
    """Agrega tablas y columnas de grupos compartidos (D3)."""
    es_pg = op.get_bind().dialect.name == "postgresql"

    if es_pg:
        op.execute("COMMIT")
        op.execute(
            "ALTER TYPE tipo_notificacion_sa_enum ADD VALUE IF NOT EXISTS 'GRUPO_DIVISION';"
        )

    op.add_column(
        "configuracion_notificaciones",
        sa.Column(
            "grupos_activo", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
    )

    op.create_table(
        "sesiones_invitado_division",
        sa.Column("id", PGUUID(as_uuid=True), primary_key=True),
        sa.Column(
            "grupo_id",
            PGUUID(as_uuid=True),
            sa.ForeignKey("grupos_division.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "invitacion_id",
            PGUUID(as_uuid=True),
            sa.ForeignKey("invitaciones_division.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "participante_id",
            PGUUID(as_uuid=True),
            sa.ForeignKey("participantes_division.id"),
            nullable=True,
        ),
        sa.Column("token_hmac", sa.String(length=64), nullable=False),
        sa.Column("rol", sa.String(length=10), nullable=False),
        sa.Column("vence_en", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cerrada_en", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_CK_SESION_ROL, name="ck_sesiones_invitado_division_rol"),
        sa.CheckConstraint(
            _CK_SESION_PARTICIPANTE, name="ck_sesiones_invitado_division_participante"
        ),
    )
    op.create_index(
        "uq_sesiones_invitado_division_token",
        "sesiones_invitado_division",
        ["token_hmac"],
        unique=True,
    )
    op.create_index(
        "ix_sesiones_invitado_division_grupo_id",
        "sesiones_invitado_division",
        ["grupo_id"],
    )
    op.create_index(
        "ix_sesiones_invitado_division_participante_id",
        "sesiones_invitado_division",
        ["participante_id"],
    )

    op.create_table(
        "claves_invitado_division",
        sa.Column("id", PGUUID(as_uuid=True), primary_key=True),
        sa.Column(
            "sesion_id",
            PGUUID(as_uuid=True),
            sa.ForeignKey("sesiones_invitado_division.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("clave", sa.String(length=100), nullable=False),
        sa.Column("hash_pedido", sa.String(length=64), nullable=False),
        sa.Column("codigo_http", sa.Integer(), nullable=False),
        sa.Column("respuesta", JSONB(), nullable=False),
        sa.Column("fecha_creacion", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "uq_claves_invitado_division_sesion_clave",
        "claves_invitado_division",
        ["sesion_id", "clave"],
        unique=True,
    )

    if es_pg:
        op.execute("ALTER TABLE sesiones_invitado_division ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE claves_invitado_division ENABLE ROW LEVEL SECURITY")

        op.add_column(
            "gastos_division",
            sa.Column("duda_por_id", PGUUID(as_uuid=True), nullable=True),
        )
        op.add_column(
            "gastos_division",
            sa.Column("duda_motivo", sa.String(length=200), nullable=True),
        )
        op.add_column(
            "gastos_division",
            sa.Column(
                "falta_aprobar", sa.Boolean(), server_default=sa.text("false"), nullable=False
            ),
        )
        op.create_foreign_key(
            "fk_gastos_division_duda_por_id",
            "gastos_division",
            "participantes_division",
            ["duda_por_id"],
            ["id"],
        )
        op.execute(
            "UPDATE gastos_division SET duda_por_id = cargado_por_id "
            "WHERE estado = 'en_duda' AND duda_por_id IS NULL"
        )
        op.create_check_constraint(
            "ck_gastos_division_duda", "gastos_division", _CK_GASTO_DUDA
        )

        op.add_column(
            "participantes_division",
            sa.Column("avisos", sa.String(length=10), server_default="todos", nullable=False),
        )
        op.create_check_constraint(
            "ck_participantes_division_avisos",
            "participantes_division",
            _CK_PARTICIPANTE_AVISOS,
        )

        op.add_column(
            "anotaciones_division",
            sa.Column(
                "congelada", sa.Boolean(), server_default=sa.text("false"), nullable=False
            ),
        )
    else:
        with op.batch_alter_table("gastos_division") as batch_op:
            batch_op.add_column(
                sa.Column("duda_por_id", PGUUID(as_uuid=True), nullable=True)
            )
            batch_op.add_column(
                sa.Column("duda_motivo", sa.String(length=200), nullable=True)
            )
            batch_op.add_column(
                sa.Column(
                    "falta_aprobar", sa.Boolean(), server_default=sa.text("false"), nullable=False
                )
            )
            batch_op.create_foreign_key(
                "fk_gastos_division_duda_por_id",
                "participantes_division",
                ["duda_por_id"],
                ["id"],
            )
        op.execute(
            "UPDATE gastos_division SET duda_por_id = cargado_por_id "
            "WHERE estado = 'en_duda' AND duda_por_id IS NULL"
        )
        with op.batch_alter_table("gastos_division") as batch_op:
            batch_op.create_check_constraint("ck_gastos_division_duda", _CK_GASTO_DUDA)

        with op.batch_alter_table("participantes_division") as batch_op:
            batch_op.add_column(
                sa.Column("avisos", sa.String(length=10), server_default="todos", nullable=False)
            )
            batch_op.create_check_constraint(
                "ck_participantes_division_avisos", _CK_PARTICIPANTE_AVISOS
            )

        with op.batch_alter_table("anotaciones_division") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "congelada", sa.Boolean(), server_default=sa.text("false"), nullable=False
                )
            )

    _rehacer_indices(con_usuario=True)

    with op.batch_alter_table("grupos_division") as batch_op:
        for columna, defecto, _nombre, _condicion in _COLUMNAS_GRUPO:
            batch_op.add_column(
                sa.Column(columna, sa.String(length=10), server_default=defecto, nullable=False)
            )
        for _columna, _defecto, nombre, condicion in _COLUMNAS_GRUPO:
            batch_op.create_check_constraint(nombre, condicion)


def downgrade() -> None:
    """Vuelve exactamente al esquema de e6b8d1f3a5c7."""
    es_pg = op.get_bind().dialect.name == "postgresql"

    op.execute("DELETE FROM notificaciones WHERE tipo = 'GRUPO_DIVISION'")
    with op.batch_alter_table("grupos_division") as batch_op:
        for columna, _defecto, nombre, _condicion in _COLUMNAS_GRUPO:
            batch_op.drop_constraint(nombre, type_="check")
            batch_op.drop_column(columna)
    # Lo congelado de una cuenta que ya no usa ese nombre no entra en los índices de antes. Sus
    # movimientos quedan iguales: solo pierden la marca del grupo.
    repetidas = (
        "SELECT a.id FROM anotaciones_division a JOIN participantes_division p "
        "ON p.id = a.participante_id "
        "WHERE a.congelada AND (p.usuario_id IS NULL OR p.usuario_id <> a.usuario_id)"
    )
    op.execute(
        "UPDATE transacciones SET anotacion_division_id = NULL "
        f"WHERE anotacion_division_id IN ({repetidas})"
    )
    op.execute(f"DELETE FROM anotaciones_division WHERE id IN ({repetidas})")
    _rehacer_indices(con_usuario=False)

    if es_pg:
        op.drop_column("anotaciones_division", "congelada")
        op.drop_constraint(
            "ck_participantes_division_avisos", "participantes_division", type_="check"
        )
        op.drop_column("participantes_division", "avisos")
        op.drop_constraint("ck_gastos_division_duda", "gastos_division", type_="check")
        op.drop_constraint(
            "fk_gastos_division_duda_por_id", "gastos_division", type_="foreignkey"
        )
        op.drop_column("gastos_division", "falta_aprobar")
        op.drop_column("gastos_division", "duda_motivo")
        op.drop_column("gastos_division", "duda_por_id")
    else:
        with op.batch_alter_table("anotaciones_division") as batch_op:
            batch_op.drop_column("congelada")
        with op.batch_alter_table("participantes_division") as batch_op:
            batch_op.drop_constraint("ck_participantes_division_avisos", type_="check")
            batch_op.drop_column("avisos")
        with op.batch_alter_table("gastos_division") as batch_op:
            batch_op.drop_constraint("ck_gastos_division_duda", type_="check")
            batch_op.drop_constraint("fk_gastos_division_duda_por_id", type_="foreignkey")
            batch_op.drop_column("falta_aprobar")
            batch_op.drop_column("duda_motivo")
            batch_op.drop_column("duda_por_id")

    op.drop_index(
        "uq_claves_invitado_division_sesion_clave", table_name="claves_invitado_division"
    )
    op.drop_table("claves_invitado_division")
    op.drop_index(
        "ix_sesiones_invitado_division_participante_id",
        table_name="sesiones_invitado_division",
    )
    op.drop_index(
        "ix_sesiones_invitado_division_grupo_id", table_name="sesiones_invitado_division"
    )
    op.drop_index(
        "uq_sesiones_invitado_division_token", table_name="sesiones_invitado_division"
    )
    op.drop_table("sesiones_invitado_division")
    op.drop_column("configuracion_notificaciones", "grupos_activo")
