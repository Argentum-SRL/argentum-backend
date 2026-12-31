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
    """MG1: c1e3a5d7f9b4 sigue a b4d6f8a0c2e5 (único head), que une división con cobros."""
    script = _script()
    assert script.get_heads() == ["c1e3a5d7f9b4"]
    assert script.get_revision("c1e3a5d7f9b4").down_revision == "b4d6f8a0c2e5"
    assert script.get_revision("f7c9e2a4b6d8").down_revision == "e6b8d1f3a5c7"
    assert set(script.get_revision("b4d6f8a0c2e5").down_revision) == {"f7c9e2a4b6d8", "e8a0c2d4f6b9"}
    assert script.get_revision("e6b8d1f3a5c7").down_revision == "d5a7c9e1f3b6"
    assert script.get_revision("d5a7c9e1f3b6").down_revision == "b4d6f8a1c3e5"
    assert script.get_revision("b4d6f8a1c3e5").down_revision == "a9c1e3f5b7d2"
    assert script.get_revision("a9c1e3f5b7d2").down_revision == "c3e5a7b9d1f4"


def test_mg2_sube_y_baja_sin_tocar_lo_que_habia():
    """MG2: crea las 13 tablas con las columnas e índices del modelo y al bajar no queda nada."""
    script = _script()
    rev_d0 = script.get_revision("a9c1e3f5b7d2")
    rev_d2 = script.get_revision("b4d6f8a1c3e5")
    rev_el = script.get_revision("d5a7c9e1f3b6")
    rev_me = script.get_revision("e6b8d1f3a5c7")
    rev_co = script.get_revision("f7c9e2a4b6d8")
    rev_tk = script.get_revision("c1e3a5d7f9b4")
    engine = create_engine("sqlite://", poolclass=StaticPool)
    base_tablas = {
        "usuarios", "billeteras", "transacciones", "deudas", "movimientos_deuda", "notificaciones",
        "configuracion_notificaciones",
    }
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE usuarios (id CHAR(32) PRIMARY KEY)"))
            conn.execute(
                text("CREATE TABLE configuracion_notificaciones (id CHAR(32) PRIMARY KEY)")
            )
            conn.execute(text("CREATE TABLE billeteras (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE transacciones (id CHAR(32) PRIMARY KEY)"))
            conn.execute(
                text(
                    "CREATE TABLE deudas ("
                    "id CHAR(32) PRIMARY KEY, usuario_id CHAR(32), moneda VARCHAR(10))"
                )
            )
            conn.execute(text("CREATE TABLE movimientos_deuda (id CHAR(32) PRIMARY KEY)"))
            conn.execute(
                text("CREATE TABLE notificaciones (id CHAR(32) PRIMARY KEY, tipo VARCHAR(40))")
            )
            conn.execute(text("INSERT INTO usuarios (id) VALUES ('a')"))
            conn.execute(text("INSERT INTO transacciones (id) VALUES ('t1')"))
            conn.execute(text("INSERT INTO deudas (id, usuario_id, moneda) VALUES ('d1', 'a', 'ARS')"))
            conn.execute(
                text("INSERT INTO notificaciones (id, tipo) VALUES ('n1', 'AVISO_CUENTA')")
            )
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                rev_d0.module.upgrade()
                rev_d2.module.upgrade()
                rev_el.module.upgrade()
                rev_me.module.upgrade()
                rev_co.module.upgrade()
                rev_tk.module.upgrade()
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
                "pase_id, transaccion_creada, estado, anotar, medio, fecha_creacion) VALUES "
                "('an1', 'g1', 'p1', 'a', 'ps1', 0, 'por_decidir', NULL, 0, '2026-12-23')"
            ))
            conn.execute(text(
                "INSERT INTO gastos_division (id, grupo_id, descripcion, fecha, moneda, total, "
                "modo, turno, estado, cargado_por_id, version, reintegro_monto, "
                "reintegro_participante_id, ajuste_monto, ajuste_participante_id, "
                "ajuste_compartido, fecha_creacion) VALUES "
                "('ga1', 'g1', 'Cena', '2026-12-23', 'ARS', 1000, 'iguales', 0, 'firme', 'p1', "
                "1, 1050, 'p1', 100, 'p1', 1, '2026-12-23')"
            ))
            conn.execute(text(
                "INSERT INTO partes_gasto_division (gasto_id, participante_id, peso, no_paga, "
                "monto, reintegro, ajuste, sin_marcar) VALUES "
                "('ga1', 'p1', 1, 0, 500, 525, 50, 1), ('ga1', 'p2', 1, 0, 500, 525, 50, 0)"
            ))
            conn.execute(text(
                "INSERT INTO items_gasto_division (id, gasto_id, orden, tipo, descripcion, "
                "monto, forma, unidades) VALUES "
                "('it1', 'ga1', 0, 'consumo', 'Cerveza', 1000, 'consumo', 3)"
            ))
            conn.execute(text(
                "INSERT INTO anotaciones_division (id, grupo_id, participante_id, usuario_id, "
                "gasto_id, transaccion_creada, estado, anotar, medio, fecha_creacion) VALUES "
                "('an2', 'g1', 'p1', 'a', 'ga1', 0, 'anotado', 1, 0, '2026-12-23'), "
                "('an3', 'g1', 'p1', 'a', 'ga1', 0, 'anotado', 1, 1, '2026-12-23')"
            ))
            conn.execute(text("UPDATE transacciones SET anotacion_division_id = 'an3' WHERE id = 't1'"))
            conn.execute(text(
                "INSERT INTO notificaciones (id, tipo) VALUES ('n2', 'GRUPO_DIVISION')"
            ))
            conn.execute(text(
                "INSERT INTO invitaciones_division (id, grupo_id, token_hmac, rol, vence_en, "
                "usos, creada_por_id, fecha_creacion) VALUES "
                "('inv1', 'g1', 'h1', 'carga', '2027-01-01', 0, 'p1', '2026-12-23')"
            ))
            conn.execute(text(
                "INSERT INTO sesiones_invitado_division (id, grupo_id, invitacion_id, "
                "participante_id, token_hmac, rol, vence_en, fecha_creacion) VALUES "
                "('s1', 'g1', 'inv1', 'p2', 't1', 'carga', '2027-01-01', '2026-12-23')"
            ))
            conn.execute(text(
                "INSERT INTO claves_invitado_division (id, sesion_id, clave, hash_pedido, "
                "codigo_http, respuesta, fecha_creacion) VALUES "
                "('c1', 's1', 'k1', 'hp', 201, '{}', '2026-12-23')"
            ))
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                rev_tk.module.downgrade()
                assert "unidades" not in {
                    c["name"] for c in inspect(conn).get_columns("items_gasto_division")
                }
                assert "sin_marcar" not in {
                    c["name"] for c in inspect(conn).get_columns("partes_gasto_division")
                }
                assert float(conn.execute(
                    text(
                        "SELECT monto FROM partes_gasto_division "
                        "WHERE gasto_id = 'ga1' AND participante_id = 'p1'"
                    )
                ).scalar_one()) == 500.0
                rev_co.module.downgrade()
                assert conn.execute(
                    text("SELECT COUNT(*) FROM notificaciones WHERE tipo = 'GRUPO_DIVISION'")
                ).scalar_one() == 0
                assert conn.execute(
                    text("SELECT COUNT(*) FROM notificaciones WHERE tipo = 'AVISO_CUENTA'")
                ).scalar_one() == 1
                assert "sesiones_invitado_division" not in inspect(conn).get_table_names()
                assert "claves_invitado_division" not in inspect(conn).get_table_names()
                assert "duda_por_id" not in {
                    c["name"] for c in inspect(conn).get_columns("gastos_division")
                }
                assert "falta_aprobar" not in {
                    c["name"] for c in inspect(conn).get_columns("gastos_division")
                }
                assert "avisos" not in {
                    c["name"] for c in inspect(conn).get_columns("participantes_division")
                }
                assert "congelada" not in {
                    c["name"] for c in inspect(conn).get_columns("anotaciones_division")
                }
                rev_me.module.downgrade()
                # medio > 0 se borra y limpia marca en transacciones; reintegros se recortan.
                assert conn.execute(
                    text("SELECT anotacion_division_id FROM transacciones WHERE id = 't1'")
                ).scalar_one() is None
                assert conn.execute(
                    text("SELECT COUNT(*) FROM anotaciones_division WHERE id = 'an3'")
                ).scalar_one() == 0
                assert float(conn.execute(
                    text("SELECT reintegro_monto FROM gastos_division WHERE id = 'ga1'")
                ).scalar_one()) == 1000.0
                assert float(conn.execute(
                    text(
                        "SELECT reintegro FROM partes_gasto_division "
                        "WHERE gasto_id = 'ga1' AND participante_id = 'p1'"
                    )
                ).scalar_one()) == 500.0
                assert "medio" not in {
                    c["name"] for c in inspect(conn).get_columns("anotaciones_division")
                }
                assert "ajuste_monto" not in {
                    c["name"] for c in inspect(conn).get_columns("gastos_division")
                }
                assert "ajuste" not in {
                    c["name"] for c in inspect(conn).get_columns("partes_gasto_division")
                }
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
