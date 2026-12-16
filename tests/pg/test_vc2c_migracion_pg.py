"""MG.2: Prueba de migración c5d9e3a7f1b2_vc2c_metas_respaldadas en PostgreSQL."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import importlib.util
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.database import Base

_CHECK_NOMBRE = "ck_metas_aportes_en_cuentas"


def _cargar_modulo_migracion():
    """Carga el archivo de la migración c5d9e3a7f1b2 como módulo Python."""
    ruta = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "c5d9e3a7f1b2_vc2c_metas_respaldadas.py"
    )
    spec = importlib.util.spec_from_file_location("mig_c5d9e3a7f1b2", ruta)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _columnas_tabla(conn, tabla: str) -> list[str]:
    rows = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t "
            "ORDER BY ordinal_position"
        ),
        {"t": tabla},
    ).fetchall()
    return [r[0] for r in rows]


def _checks_tabla(conn, tabla: str) -> set[str]:
    rows = conn.execute(
        text(
            "SELECT con.conname FROM pg_constraint con "
            "JOIN pg_class rel ON rel.oid = con.conrelid "
            "JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace "
            "WHERE nsp.nspname = 'public' AND rel.relname = :t "
            "AND con.contype = 'c'"
        ),
        {"t": tabla},
    ).fetchall()
    return {r[0] for r in rows}


def _hash_tabla(conn, tabla: str, columnas: list[str]) -> str:
    cols_sql = ", ".join(f'"{c}"' for c in columnas)
    rows = conn.execute(
        text(f'SELECT {cols_sql} FROM "{tabla}" ORDER BY id')
    ).fetchall()
    h = hashlib.md5()
    for r in rows:
        h.update(repr(tuple(r)).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def test_mg2_migracion_vc2c_upgrade_downgrade_pg(pg_engine):
    """MG.2: downgrade, datos, hashes, upgrade, CHECK negativo, downgrade y 2do upgrade."""
    mig = _cargar_modulo_migracion()
    try:
        # 1. Partir de create_all y correr downgrade()
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            cols_metas_viejas = _columnas_tabla(conn, "metas")
            assert "aportes_en_cuentas" not in cols_metas_viejas
            assert _CHECK_NOMBRE not in _checks_tabla(conn, "metas")
            cols_mc = _columnas_tabla(conn, "metas_cuentas")

        # 2. Insertar 1 persona, 1 cuenta, 2 metas (ARS 300000.00, USD 150.50) y 1 metas_cuentas
        uid = uuid4()
        cid = uuid4()
        bid = uuid4()
        m_ars_id = uuid4()
        m_usd_id = uuid4()
        mc_id = uuid4()
        base_dt = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)

        with pg_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO usuarios ("
                    "id, email, nombre, auth_provider, rol, estado, "
                    "moneda_principal, moneda_secundaria_activa, tipo_dolar, "
                    "password_configurada, onboarding_completo, "
                    "email_verificado, telefono_verificado, fecha_registro, "
                    "is_admin, intentos_fallidos_login, "
                    "modal_bienvenida_financiera_visto"
                    ") VALUES ("
                    ":id, :email, 'Persona MG2', 'email', 'usuario', 'activo', "
                    "'ARS', false, 'blue', false, true, true, false, :dt, "
                    "false, 0, false)"
                ),
                {"id": uid, "email": f"mg2_vc2c_{uid.hex[:6]}@test.com", "dt": base_dt},
            )
            conn.execute(
                text(
                    "INSERT INTO contenedores ("
                    "id, usuario_id, nombre, es_efectivo, orden, origen, "
                    "aviso_union_pendiente, fecha_creacion"
                    ") VALUES ("
                    ":cid, :uid, 'Galicia', false, 0, 'alta', false, :dt)"
                ),
                {"cid": cid, "uid": uid, "dt": base_dt},
            )
            conn.execute(
                text(
                    "INSERT INTO billeteras ("
                    "id, usuario_id, contenedor_id, nombre, moneda, saldo_actual, "
                    "saldo_inicial, es_principal, es_efectivo, es_inversion, "
                    "tipo_cuenta, proposito_apartado, principal_de_moneda, "
                    "orden_en_contenedor, tiene_punto_partida, estado, fecha_creacion"
                    ") VALUES ("
                    ":bid, :uid, :cid, 'Reserva', 'ARS', 300000.00, "
                    "300000.00, false, false, false, "
                    "'apartado', 'ahorro', false, 0, true, 'activa', :dt)"
                ),
                {"bid": bid, "uid": uid, "cid": cid, "dt": base_dt},
            )
            conn.execute(
                text(
                    "INSERT INTO metas ("
                    "id, usuario_id, nombre, monto_objetivo, moneda, "
                    "monto_actual, estado, fecha_creacion"
                    ") VALUES "
                    "(:m1, :uid, 'Viaje', 1000000.00, 'ARS', 300000.00, 'activa', :dt), "
                    "(:m2, :uid, 'Dólares', 500.00, 'USD', 150.50, 'activa', :dt)"
                ),
                {"m1": m_ars_id, "m2": m_usd_id, "uid": uid, "dt": base_dt},
            )
            conn.execute(
                text(
                    "INSERT INTO metas_cuentas (id, meta_id, billetera_id, fecha_creacion) "
                    "VALUES (:id, :mid, :bid, :dt)"
                ),
                {"id": mc_id, "mid": m_ars_id, "bid": bid, "dt": base_dt},
            )

        with pg_engine.connect() as conn:
            h_metas_antes = _hash_tabla(conn, "metas", cols_metas_viejas)
            h_mc_antes = _hash_tabla(conn, "metas_cuentas", cols_mc)

        # 3. upgrade() y verificar columna, valor 0.00, CHECK negativo y hashes
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            cols_up1 = _columnas_tabla(conn, "metas")
            assert "aportes_en_cuentas" in cols_up1
            assert _CHECK_NOMBRE in _checks_tabla(conn, "metas")

            vals_up1 = dict(
                conn.execute(
                    text("SELECT id, aportes_en_cuentas FROM metas")
                ).fetchall()
            )
            assert vals_up1[m_ars_id] == Decimal("0.00")
            assert vals_up1[m_usd_id] == Decimal("0.00")
            assert _hash_tabla(conn, "metas", cols_metas_viejas) == h_metas_antes
            assert _hash_tabla(conn, "metas_cuentas", cols_mc) == h_mc_antes

        # Verificar CHECK ck_metas_aportes_en_cuentas en savepoints (UPDATE e INSERT)
        with pg_engine.begin() as conn:
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "UPDATE metas SET aportes_en_cuentas = -1 WHERE id = :id"
                        ),
                        {"id": m_ars_id},
                    )
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "INSERT INTO metas ("
                            "id, usuario_id, nombre, monto_objetivo, moneda, "
                            "monto_actual, aportes_en_cuentas, estado, fecha_creacion"
                            ") VALUES ("
                            ":id, :uid, 'Negativa', 100.00, 'ARS', "
                            "0.00, -1, 'activa', :dt)"
                        ),
                        {"id": uuid4(), "uid": uid, "dt": base_dt},
                    )

        # 4. downgrade() -> columnas exactas de antes y hashes iguales
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert _columnas_tabla(conn, "metas") == cols_metas_viejas
            assert _CHECK_NOMBRE not in _checks_tabla(conn, "metas")
            assert _hash_tabla(conn, "metas", cols_metas_viejas) == h_metas_antes
            assert _hash_tabla(conn, "metas_cuentas", cols_mc) == h_mc_antes

        # 5. upgrade() otra vez -> igual que la primera
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            assert _columnas_tabla(conn, "metas") == cols_up1
            assert _CHECK_NOMBRE in _checks_tabla(conn, "metas")
            vals_up2 = dict(
                conn.execute(
                    text("SELECT id, aportes_en_cuentas FROM metas")
                ).fetchall()
            )
            assert vals_up2 == vals_up1
            assert _hash_tabla(conn, "metas", cols_metas_viejas) == h_metas_antes
            assert _hash_tabla(conn, "metas_cuentas", cols_mc) == h_mc_antes
    finally:
        # Dejar el esquema limpio como lo deja create_all para el resto de tests/pg
        with pg_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        Base.metadata.create_all(bind=pg_engine)
