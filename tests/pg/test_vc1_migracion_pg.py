"""MG.2: Prueba de migración a7c3e9b1d5f2_vc1_contenedores_y_cuentas en PostgreSQL."""
from __future__ import annotations

from datetime import date, datetime, timezone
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
from app.core.entidades import ENTIDADES

_COLUMNAS_NUEVAS = {
    "contenedor_id",
    "tipo_cuenta",
    "proposito_apartado",
    "principal_de_moneda",
    "orden_en_contenedor",
    "tope_tasa",
    "pf_monto",
    "pf_fecha_constitucion",
    "pf_fecha_vencimiento",
    "pf_modalidad",
}

_TIPOS_NUEVOS = {
    "origen_contenedor_enum",
    "tipo_cuenta_enum",
    "proposito_apartado_enum",
    "modalidad_plazo_fijo_enum",
}


def _cargar_modulo_migracion():
    """Carga el archivo de la migración a7c3e9b1d5f2 como módulo Python."""
    ruta = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "a7c3e9b1d5f2_vc1_contenedores_y_cuentas.py"
    )
    spec = importlib.util.spec_from_file_location("mig_a7c3e9b1d5f2", ruta)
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


def _tablas_public(conn) -> set[str]:
    rows = conn.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    ).fetchall()
    return {r[0] for r in rows}


def _tipos_enum_public(conn) -> set[str]:
    rows = conn.execute(
        text(
            "SELECT t.typname FROM pg_type t "
            "JOIN pg_namespace n ON n.oid = t.typnamespace "
            "WHERE n.nspname = 'public' AND t.typtype = 'e'"
        )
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


def _snapshot_contenedores(conn) -> list[tuple]:
    """Devuelve resumen de contenedores y sus cuentas sin ids de contenedor."""
    rows = conn.execute(
        text(
            "SELECT c.usuario_id, c.orden, c.nombre, c.entidad_id, "
            "c.es_efectivo, c.origen::text, c.aviso_union_pendiente, "
            "b.id, b.orden_en_contenedor, b.tipo_cuenta::text, b.principal_de_moneda "
            "FROM contenedores c "
            "JOIN billeteras b ON b.contenedor_id = c.id "
            "ORDER BY c.usuario_id, c.orden, b.orden_en_contenedor"
        )
    ).fetchall()
    return [tuple(r) for r in rows]


def test_mg2_migracion_vc1_upgrade_downgrade_pg(pg_engine):
    """MG.2: downgrade desde create_all, relleno, 4 CHECK, hashes e idempotencia."""
    mig = _cargar_modulo_migracion()
    try:
        # 1. Partir de create_all y correr downgrade()
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            tablas_sin = _tablas_public(conn)
            assert "contenedores" not in tablas_sin
            assert "metas_cuentas" not in tablas_sin
            cols_viejas_bill = _columnas_tabla(conn, "billeteras")
            assert _COLUMNAS_NUEVAS.isdisjoint(set(cols_viejas_bill))
            assert _TIPOS_NUEVOS.isdisjoint(_tipos_enum_public(conn))
            cols_tx = _columnas_tabla(conn, "transacciones")
            cols_tr = _columnas_tabla(conn, "transferencias_internas")

        # 2. Insertar 4 personas con cuentas UP.1, UP.2, UP.3, UP.4, UP.6, UP.7
        u1, u2, u3, u4 = uuid4(), uuid4(), uuid4(), uuid4()
        cat_id = uuid4()
        base_dt = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)

        ids = {
            "up1_ars": uuid4(),
            "up1_usd": uuid4(),
            "up2_ars": uuid4(),
            "up2_usd": uuid4(),
            "up3_ars": uuid4(),
            "up3_usd": uuid4(),
            "up4_ars": uuid4(),
            "up4_usd": uuid4(),
            "up6_arch": uuid4(),
            "up6_act": uuid4(),
            "up7_1": uuid4(),
            "up7_2": uuid4(),
        }

        with pg_engine.begin() as conn:
            for idx, uid in enumerate((u1, u2, u3, u4), start=1):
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
                        ":id, :email, :nom, 'email', 'usuario', 'activo', "
                        "'ARS', false, 'blue', false, true, true, false, :dt, "
                        "false, 0, false)"
                    ),
                    {
                        "id": uid,
                        "email": f"mg2_u{idx}_{uid.hex[:6]}@test.com",
                        "nom": f"Persona {idx}",
                        "dt": base_dt,
                    },
                )

            conn.execute(
                text(
                    "INSERT INTO categorias (id, nombre, tipo, estado) "
                    "VALUES (:id, :nom, 'egreso', 'activa')"
                ),
                {"id": cat_id, "nom": f"CatMG2_{cat_id.hex[:6]}"},
            )

            def _dt(dia: int, hora: int) -> datetime:
                return datetime(2026, 6, dia, hora, 0, tzinfo=timezone.utc)

            cuentas_sql = [
                # Persona 1: UP.1 (Galicia ARS + USD) + UP.2 (Efectivo ARS + USD arch)
                (
                    ids["up1_ars"], u1, "Galicia", "ARS", Decimal("10000"),
                    False, False, False, "galicia", "activa", _dt(1, 12),
                ),
                (
                    ids["up1_usd"], u1, "Galicia USD", "USD", Decimal("250"),
                    False, False, False, "galicia", "activa", _dt(1, 13),
                ),
                (
                    ids["up2_ars"], u1, "Efectivo Pesos", "ARS", Decimal("5000"),
                    False, True, False, None, "activa", _dt(2, 12),
                ),
                (
                    ids["up2_usd"], u1, "Efectivo Dólares", "USD", Decimal("100"),
                    False, True, False, None, "archivada", _dt(2, 13),
                ),
                # Persona 2: UP.3 (Santander inferido sin entidad_id)
                (
                    ids["up3_ars"], u2, "Santander", "ARS", Decimal("20000"),
                    True, False, False, None, "activa", _dt(1, 12),
                ),
                (
                    ids["up3_usd"], u2, "Santander", "USD", Decimal("500"),
                    False, False, False, None, "activa", _dt(1, 14),
                ),
                # Persona 3: UP.4 (IOL ARS día a día + IOL USD inversión)
                (
                    ids["up4_ars"], u3, "IOL Pesos", "ARS", Decimal("30000"),
                    False, False, False, "iol", "activa", _dt(1, 12),
                ),
                (
                    ids["up4_usd"], u3, "IOL Dólares", "USD", Decimal("800"),
                    False, False, True, "iol", "activa", _dt(1, 15),
                ),
                # Persona 4: UP.6 (archivada + activa BBVA) + UP.7 (sin entidad)
                (
                    ids["up6_arch"], u4, "BBVA vieja", "ARS", Decimal("0"),
                    True, False, False, "bbva", "archivada", _dt(1, 12),
                ),
                (
                    ids["up6_act"], u4, "BBVA nueva", "ARS", Decimal("12000"),
                    False, False, False, "bbva", "activa", _dt(1, 13),
                ),
                (
                    ids["up7_1"], u4, "Cuenta sueldo", "ARS", Decimal("9000"),
                    False, False, False, None, "activa", _dt(3, 12),
                ),
                (
                    ids["up7_2"], u4, "Ahorros", "ARS", Decimal("4000"),
                    False, False, False, None, "activa", _dt(4, 12),
                ),
            ]
            for (
                bid, uid, nom, mon, saldo, ppal, efec, inv, ent, est, fc
            ) in cuentas_sql:
                conn.execute(
                    text(
                        "INSERT INTO billeteras ("
                        "id, usuario_id, nombre, moneda, saldo_actual, saldo_inicial, "
                        "es_principal, es_efectivo, es_inversion, entidad_id, "
                        "tiene_punto_partida, estado, fecha_creacion"
                        ") VALUES ("
                        ":id, :uid, :nom, :mon, :s, :s, :ppal, :efec, :inv, "
                        ":ent, true, :est, :fc)"
                    ),
                    {
                        "id": bid,
                        "uid": uid,
                        "nom": nom,
                        "mon": mon,
                        "s": saldo,
                        "ppal": ppal,
                        "efec": efec,
                        "inv": inv,
                        "ent": ent,
                        "est": est,
                        "fc": fc,
                    },
                )

            # 3 transacciones + 1 transferencia interna
            for i, (uid, bid, mto) in enumerate(
                [
                    (u1, ids["up1_ars"], Decimal("1500")),
                    (u2, ids["up3_ars"], Decimal("2500")),
                    (u4, ids["up7_1"], Decimal("3500")),
                ],
                start=1,
            ):
                conn.execute(
                    text(
                        "INSERT INTO transacciones ("
                        "id, usuario_id, tipo, monto, moneda, fecha, descripcion, "
                        "categoria_id, metodo_pago, billetera_id, origen, "
                        "es_padre_cuotas, es_cuota_hija, saldo_aplicado, fecha_creacion"
                        ") VALUES ("
                        ":id, :uid, 'egreso', :mto, 'ARS', :fec, :desc, :cat, "
                        "'debito', :bid, 'manual', false, false, true, :dt)"
                    ),
                    {
                        "id": uuid4(),
                        "uid": uid,
                        "mto": mto,
                        "fec": date(2026, 6, 10),
                        "desc": f"Gasto MG2 #{i}",
                        "cat": cat_id,
                        "bid": bid,
                        "dt": base_dt,
                    },
                )

            conn.execute(
                text(
                    "INSERT INTO transferencias_internas ("
                    "id, usuario_id, billetera_origen_id, billetera_destino_id, "
                    "monto, moneda, fecha, fecha_creacion"
                    ") VALUES ("
                    ":id, :uid, :orig, :dest, 1000, 'ARS', :fec, :dt)"
                ),
                {
                    "id": uuid4(),
                    "uid": u4,
                    "orig": ids["up7_1"],
                    "dest": ids["up7_2"],
                    "fec": date(2026, 6, 11),
                    "dt": base_dt,
                },
            )

        # Guardar hashes antes del upgrade
        with pg_engine.connect() as conn:
            h_bill_antes = _hash_tabla(conn, "billeteras", cols_viejas_bill)
            h_tx_antes = _hash_tabla(conn, "transacciones", cols_tx)
            h_tr_antes = _hash_tabla(conn, "transferencias_internas", cols_tr)

        # 3. upgrade() y verificar resultados + 4 CHECK + hashes
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM billeteras WHERE contenedor_id IS NULL")
            ).scalar() == 0

            # Verificar contenedores de cada persona
            conts = conn.execute(
                text(
                    "SELECT usuario_id, nombre, entidad_id, es_efectivo, "
                    "orden, origen::text, aviso_union_pendiente "
                    "FROM contenedores ORDER BY usuario_id, orden"
                )
            ).mappings().all()
            por_u = {}
            for r in conts:
                por_u.setdefault(r["usuario_id"], []).append(dict(r))

            assert len(por_u[u1]) == 2
            assert por_u[u1][0]["nombre"] == "Galicia"
            assert por_u[u1][0]["origen"] == "union_automatica"
            assert por_u[u1][0]["aviso_union_pendiente"] is True
            assert por_u[u1][1]["nombre"] == "Efectivo"
            assert por_u[u1][1]["es_efectivo"] is True
            assert por_u[u1][1]["origen"] == "union_automatica"
            assert por_u[u1][1]["aviso_union_pendiente"] is False

            assert len(por_u[u2]) == 1
            assert por_u[u2][0]["nombre"] == ENTIDADES["santander"]["nombre"]
            assert por_u[u2][0]["entidad_id"] == "santander"
            assert por_u[u2][0]["aviso_union_pendiente"] is True

            assert len(por_u[u3]) == 1
            assert por_u[u3][0]["nombre"] == ENTIDADES["iol"]["nombre"]
            assert por_u[u3][0]["entidad_id"] == "iol"

            assert len(por_u[u4]) == 3
            assert [c["nombre"] for c in por_u[u4]] == [
                ENTIDADES["bbva"]["nombre"],
                "Cuenta sueldo",
                "Ahorros",
            ]

            bills = {
                r["id"]: dict(r)
                for r in conn.execute(
                    text(
                        "SELECT id, tipo_cuenta::text, principal_de_moneda, "
                        "orden_en_contenedor FROM billeteras"
                    )
                ).mappings().all()
            }
            assert bills[ids["up1_ars"]]["principal_de_moneda"] is True
            assert bills[ids["up1_usd"]]["principal_de_moneda"] is True
            assert bills[ids["up2_ars"]]["principal_de_moneda"] is True
            assert bills[ids["up2_usd"]]["principal_de_moneda"] is False
            assert bills[ids["up4_ars"]]["tipo_cuenta"] == "dia_a_dia"
            assert bills[ids["up4_ars"]]["principal_de_moneda"] is True
            assert bills[ids["up4_usd"]]["tipo_cuenta"] == "inversion"
            assert bills[ids["up4_usd"]]["principal_de_moneda"] is False
            assert bills[ids["up6_arch"]]["principal_de_moneda"] is False
            assert bills[ids["up6_act"]]["principal_de_moneda"] is True

            assert _hash_tabla(conn, "billeteras", cols_viejas_bill) == h_bill_antes
            assert _hash_tabla(conn, "transacciones", cols_tx) == h_tx_antes
            assert _hash_tabla(conn, "transferencias_internas", cols_tr) == h_tr_antes

            snap_1 = _snapshot_contenedores(conn)

        # Probar los 4 CHECK en savepoints
        with pg_engine.begin() as conn:
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "UPDATE billeteras SET es_inversion = true "
                            "WHERE id = :id"
                        ),
                        {"id": ids["up1_ars"]},
                    )
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "UPDATE billeteras SET tipo_cuenta = 'apartado' "
                            "WHERE id = :id"
                        ),
                        {"id": ids["up1_ars"]},
                    )
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "UPDATE billeteras SET pf_monto = 1000, "
                            "pf_fecha_constitucion = '2026-06-01', "
                            "pf_fecha_vencimiento = '2026-07-01', "
                            "pf_modalidad = 'tradicional' "
                            "WHERE id = :id"
                        ),
                        {"id": ids["up1_ars"]},
                    )
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        text(
                            "UPDATE billeteras SET pf_monto = 1000 "
                            "WHERE id = :id"
                        ),
                        {"id": ids["up4_usd"]},
                    )

        # 4. downgrade() y verificar esquema + hashes idénticos
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert _columnas_tabla(conn, "billeteras") == cols_viejas_bill
            assert "contenedores" not in _tablas_public(conn)
            assert "metas_cuentas" not in _tablas_public(conn)
            assert _TIPOS_NUEVOS.isdisjoint(_tipos_enum_public(conn))
            assert _hash_tabla(conn, "billeteras", cols_viejas_bill) == h_bill_antes
            assert _hash_tabla(conn, "transacciones", cols_tx) == h_tx_antes
            assert _hash_tabla(conn, "transferencias_internas", cols_tr) == h_tr_antes

        # 5. upgrade() de nuevo: mismo resultado que la primera vez
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            assert _snapshot_contenedores(conn) == snap_1
            assert _hash_tabla(conn, "billeteras", cols_viejas_bill) == h_bill_antes
    finally:
        # Dejar el esquema limpio como lo deja create_all para el resto de tests/pg
        with pg_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        Base.metadata.create_all(bind=pg_engine)
