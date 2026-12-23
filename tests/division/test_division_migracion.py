"""
7.14 D0 — Migración a9c1e3f5b7d2 (10 tablas de la división): head único, sube y baja en SQLite
en memoria sobre tablas mínimas, con las mismas columnas que los modelos y sin tocar lo que había.
"""
from __future__ import annotations

from pathlib import Path

from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from tests.division.ayuda_division import TABLAS

RAIZ = Path(__file__).resolve().parents[2]


def _script() -> ScriptDirectory:
    cfg = AlembicConfig(str(RAIZ / "alembic.ini"))
    cfg.set_main_option("script_location", str(RAIZ / "alembic"))
    return ScriptDirectory.from_config(cfg)


def test_mg1_head_unico_sobre_deudas():
    """MG1: d5a7c9e1f3b6 sigue a b4d6f8a1c3e5 (sobre a9c1e3f5b7d2) y es el único head."""
    script = _script()
    assert script.get_heads() == ["d5a7c9e1f3b6"]
    assert script.get_revision("d5a7c9e1f3b6").down_revision == "b4d6f8a1c3e5"
    assert script.get_revision("b4d6f8a1c3e5").down_revision == "a9c1e3f5b7d2"
    assert script.get_revision("a9c1e3f5b7d2").down_revision == "c3e5a7b9d1f4"


def test_mg2_sube_y_baja_sin_tocar_lo_que_habia():
    """MG2: crea las 11 tablas con las columnas e índices del modelo y al bajar no queda nada."""
    script = _script()
    rev_d0 = script.get_revision("a9c1e3f5b7d2")
    rev_d2 = script.get_revision("b4d6f8a1c3e5")
    rev_el = script.get_revision("d5a7c9e1f3b6")
    engine = create_engine("sqlite://", poolclass=StaticPool)
    base_tablas = {"usuarios", "billeteras", "transacciones", "deudas", "movimientos_deuda"}
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE usuarios (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE billeteras (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE transacciones (id CHAR(32) PRIMARY KEY)"))
            conn.execute(
                text(
                    "CREATE TABLE deudas ("
                    "id CHAR(32) PRIMARY KEY, usuario_id CHAR(32), moneda VARCHAR(10))"
                )
            )
            conn.execute(text("CREATE TABLE movimientos_deuda (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("INSERT INTO usuarios (id) VALUES ('a')"))
            conn.execute(text("INSERT INTO transacciones (id) VALUES ('t1')"))
            conn.execute(text("INSERT INTO deudas (id, usuario_id, moneda) VALUES ('d1', 'a', 'ARS')"))
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                rev_d0.module.upgrade()
                rev_d2.module.upgrade()
                rev_el.module.upgrade()
            insp = inspect(conn)
            assert set(insp.get_table_names()) == base_tablas | {t.__tablename__ for t in TABLAS}
            for modelo in TABLAS:
                nombre = modelo.__tablename__
                assert {c["name"] for c in insp.get_columns(nombre)} == {
                    c.name for c in modelo.__table__.columns
                }, nombre
                assert {i["name"] for i in insp.get_indexes(nombre)} == {
                    i.name for i in modelo.__table__.indexes
                }, nombre
                assert {c["name"] for c in insp.get_check_constraints(nombre) if c["name"]} >= {
                    c.name for c in modelo.__table__.constraints
                    if c.name and str(c.name).startswith("ck_")
                }, nombre
            assert "anotacion_division_id" in {c["name"] for c in insp.get_columns("transacciones")}
            assert "grupo_division_id" in {c["name"] for c in insp.get_columns("deudas")}
            assert conn.execute(text("SELECT anotacion_division_id FROM transacciones")).scalar_one() is None
            assert conn.execute(text("SELECT grupo_division_id FROM deudas")).scalar_one() is None
            conn.execute(text(
                "INSERT INTO grupos_division (id, dueno_id, nombre, moneda, estado, aprueba_dueno, "
                "version, fecha_creacion) VALUES ('g1', 'a', 'Viaje', 'ARS', 'borrado', 0, 1, "
                "'2026-12-23')"
            ))
            conn.execute(text(
                "INSERT INTO participantes_division (id, grupo_id, usuario_id, nombre, "
                "clave_persona, peso, rol, es_pozo, anotar, activo, fecha_creacion) VALUES "
                "('p1', 'g1', 'a', 'Ana', 'ana', 1, 'dueno', 0, 'preguntar', 1, '2026-12-23'), "
                "('p2', 'g1', NULL, 'Beto', 'beto', 1, 'carga', 0, 'siempre', 1, '2026-12-23')"
            ))
            conn.execute(text(
                "INSERT INTO pases_division (id, grupo_id, de_id, a_id, monto, moneda, fecha, "
                "estado, tipo, cargado_por_id, fecha_creacion) VALUES "
                "('ps1', 'g1', 'p2', 'p1', 100, 'ARS', '2026-12-23', 'confirmado', 'perdon', "
                "'p1', '2026-12-23')"
            ))
            conn.execute(text(
                "INSERT INTO anotaciones_division (id, grupo_id, participante_id, usuario_id, "
                "pase_id, transaccion_creada, estado, anotar, fecha_creacion) VALUES "
                "('an1', 'g1', 'p1', 'a', 'ps1', 0, 'por_decidir', NULL, '2026-12-23')"
            ))
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                rev_el.module.downgrade()
                # Estados nuevos pasan a solo_deuda y los perdones quedan como pases.
                assert conn.execute(
                    text("SELECT estado FROM anotaciones_division WHERE id = 'an1'")
                ).scalar_one() == "solo_deuda"
                assert conn.execute(text("SELECT COUNT(*) FROM pases_division")).scalar_one() == 1
                assert "tipo" not in {c["name"] for c in inspect(conn).get_columns("pases_division")}
                assert "anotar" not in {
                    c["name"] for c in inspect(conn).get_columns("participantes_division")
                }
                assert "anotar" not in {
                    c["name"] for c in inspect(conn).get_columns("anotaciones_division")
                }
                rev_d2.module.downgrade()
                # Un grupo borrado no frena la bajada: queda archivado.
                assert conn.execute(text("SELECT estado FROM grupos_division")).scalar_one() == "archivado"
                rev_d0.module.downgrade()
            insp = inspect(conn)
            assert set(insp.get_table_names()) == base_tablas
            assert "anotacion_division_id" not in {c["name"] for c in insp.get_columns("transacciones")}
            assert "grupo_division_id" not in {c["name"] for c in insp.get_columns("deudas")}
            assert conn.execute(text("SELECT id FROM usuarios")).scalar_one() == "a"
    finally:
        engine.dispose()
