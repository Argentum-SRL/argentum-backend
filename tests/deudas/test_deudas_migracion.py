"""
7.1 T0 — Migración d7b3e9f1a5c8 (deudas y movimientos_deuda): head único, sube y baja en
SQLite en memoria sobre tablas mínimas sin tocar las filas que ya estaban.
"""
from __future__ import annotations

from pathlib import Path

from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

RAIZ = Path(__file__).resolve().parents[2]


def _script() -> ScriptDirectory:
    cfg = AlembicConfig(str(RAIZ / "alembic.ini"))
    cfg.set_main_option("script_location", str(RAIZ / "alembic"))
    return ScriptDirectory.from_config(cfg)


def test_m1_head_unico_sobre_aviso_cuenta():
    """M1: d7b3e9f1a5c8 sigue a f3a5c7e9b1d4; desde el débito automático de la tarjeta (28/12) el head es a7c9e1b3d5f8."""
    script = _script()
    assert script.get_heads() == ["a7c9e1b3d5f8"]
    assert script.get_revision("d7b3e9f1a5c8").down_revision == "f3a5c7e9b1d4"


def test_m2_sube_y_baja_sin_tocar_transacciones():
    """M2: crea las 2 tablas y las 2 columnas (en NULL) y al bajar deja todo como estaba."""
    rev = _script().get_revision("d7b3e9f1a5c8")
    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE usuarios (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE billeteras (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text(
                "CREATE TABLE transacciones (id CHAR(32) PRIMARY KEY, tipo VARCHAR(10), "
                "monto NUMERIC(15, 2))"
            ))
            conn.execute(text(
                "INSERT INTO transacciones (id, tipo, monto) VALUES "
                "('a', 'egreso', 100.00), ('b', 'ingreso', 250.50)"
            ))
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                rev.module.upgrade()
            insp = inspect(conn)
            tablas = set(insp.get_table_names())
            assert {"deudas", "movimientos_deuda"} <= tablas
            columnas = {c["name"] for c in insp.get_columns("transacciones")}
            assert {"movimiento_deuda_id", "rol_deuda"} <= columnas
            filas = conn.execute(text(
                "SELECT id, tipo, monto, movimiento_deuda_id, rol_deuda FROM transacciones "
                "ORDER BY id"
            )).fetchall()
            assert [tuple(f) for f in filas] == [
                ("a", "egreso", 100, None, None),
                ("b", "ingreso", 250.5, None, None),
            ]
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                rev.module.downgrade()
            insp = inspect(conn)
            assert not {"deudas", "movimientos_deuda"} & set(insp.get_table_names())
            assert {c["name"] for c in insp.get_columns("transacciones")} == {"id", "tipo", "monto"}
            assert conn.execute(text("SELECT COUNT(*) FROM transacciones")).scalar_one() == 2
    finally:
        engine.dispose()
