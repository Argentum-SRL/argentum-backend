"""Pruebas de modelo y migración en SQLite (Parte M — fase_vc2c_metas_respaldadas)."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

RAIZ = Path(__file__).resolve().parents[1]


def test_mg1_alembic_head_unico_vc2c():
    """MG.1: alembic heads tiene un único head c5d9e3a7f1b2 con down_revision a7c3e9b1d5f2."""
    ini_path = RAIZ / "alembic.ini"
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(RAIZ / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)

    assert script.get_heads() == ["c5d9e3a7f1b2"]
    rev = script.get_revision("c5d9e3a7f1b2")
    assert rev is not None
    assert rev.down_revision == "a7c3e9b1d5f2"


def test_mg3_migracion_vc2c_en_sqlite():
    """MG.3: upgrade y downgrade corren en SQLite con una tabla metas mínima de 2 filas."""
    ini_path = RAIZ / "alembic.ini"
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(RAIZ / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)
    rev = script.get_revision("c5d9e3a7f1b2")
    assert rev is not None

    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE metas ("
                    "id TEXT PRIMARY KEY, "
                    "nombre VARCHAR(100) NOT NULL, "
                    "monto_objetivo NUMERIC(15, 2) NOT NULL, "
                    "monto_actual NUMERIC(15, 2) NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO metas (id, nombre, monto_objetivo, monto_actual) VALUES "
                    "('m1', 'Viaje', 1000000.00, 300000.00), "
                    "('m2', 'Reserva USD', 1000.00, 150.50)"
                )
            )

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.upgrade()

            cols_up = {c["name"] for c in inspect(conn).get_columns("metas")}
            assert "aportes_en_cuentas" in cols_up

            filas = conn.execute(
                text(
                    "SELECT id, monto_actual, aportes_en_cuentas "
                    "FROM metas ORDER BY id"
                )
            ).fetchall()
            assert len(filas) == 2
            assert Decimal(str(filas[0][1])) == Decimal("300000.00")
            assert Decimal(str(filas[0][2])) == Decimal("0")
            assert Decimal(str(filas[1][1])) == Decimal("150.50")
            assert Decimal(str(filas[1][2])) == Decimal("0")

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.downgrade()

            cols_down = {c["name"] for c in inspect(conn).get_columns("metas")}
            assert "aportes_en_cuentas" not in cols_down
            filas_down = conn.execute(
                text("SELECT id, monto_actual FROM metas ORDER BY id")
            ).fetchall()
            assert len(filas_down) == 2
            assert Decimal(str(filas_down[0][1])) == Decimal("300000.00")
            assert Decimal(str(filas_down[1][1])) == Decimal("150.50")
    finally:
        engine.dispose()
