"""Prueba PostgreSQL de la migración b5d7f9a1c3e6 (cobros_persona y patrones_persona)."""
from __future__ import annotations

from datetime import date, datetime, timezone
import importlib.util
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.core.database import Base
from app.models.cobro_persona import CobroPersona
from app.models.patron_persona import PatronPersona
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.services import usuario_service


def _cargar_migracion():
    ruta = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "b5d7f9a1c3e6_cobros_y_patrones_persona.py"
    )
    spec = importlib.util.spec_from_file_location("mig_b5d7f9a1c3e6", ruta)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _tablas_public(conn) -> set[str]:
    filas = conn.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    ).fetchall()
    return {f[0] for f in filas}


def _columnas_tabla(conn, tabla: str) -> set[str]:
    filas = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t"
        ),
        {"t": tabla},
    ).fetchall()
    return {f[0] for f in filas}


def test_migracion_cobros_y_patrones_ida_y_vuelta_pg(pg_engine):
    """Ida y vuelta de b5d7f9a1c3e6 en PostgreSQL sin tocar usuarios, con RLS e índice único."""
    mig = _cargar_migracion()
    try:
        # 1. Partir de create_all y bajar la migración
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            tablas = _tablas_public(conn)
            assert "cobros_persona" not in tablas
            assert "patrones_persona" not in tablas
            assert "mes_modo" not in _columnas_tabla(conn, "usuarios")

        # 2. Insertar un usuario existente antes de subir
        uid = uuid4()
        email = f"pg_s2_{uid.hex[:8]}@test.com"
        ahora = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        with pg_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO usuarios ("
                    "id, email, nombre, auth_provider, rol, estado, "
                    "moneda_principal, moneda_secundaria_activa, tipo_dolar, "
                    "password_configurada, onboarding_completo, email_verificado, "
                    "telefono_verificado, fecha_registro, is_admin, "
                    "intentos_fallidos_login, modal_bienvenida_financiera_visto"
                    ") VALUES ("
                    ":id, :email, 'Lucía', 'email', 'usuario', 'activo', "
                    "'ARS', false, 'blue', false, true, true, false, :dt, "
                    "false, 0, false)"
                ),
                {"id": uid, "email": email, "dt": ahora},
            )

        # 3. Subir y verificar tablas, columna, RLS, índice único y usuario intacto
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            tablas = _tablas_public(conn)
            assert {"cobros_persona", "patrones_persona"} <= tablas
            assert "mes_modo" in _columnas_tabla(conn, "usuarios")
            fila_u = conn.execute(
                text("SELECT email, mes_modo FROM usuarios WHERE id = :id"),
                {"id": uid},
            ).one()
            assert fila_u == (email, "fijo")

            for tabla in ("cobros_persona", "patrones_persona"):
                rls = conn.execute(
                    text(
                        "SELECT relrowsecurity FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relname = :t"
                    ),
                    {"t": tabla},
                ).scalar_one()
                assert rls is True

            idx_unico = conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'cobros_persona' "
                    "AND indexname = 'uq_cobros_persona_arranca_mes'"
                )
            ).scalar_one_or_none()
            assert idx_unico == "uq_cobros_persona_arranca_mes"

        # 4. Bajar y volver a subir: usuario sigue intacto
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert "cobros_persona" not in _tablas_public(conn)
            assert "mes_modo" not in _columnas_tabla(conn, "usuarios")
            assert (
                conn.execute(
                    text("SELECT email FROM usuarios WHERE id = :id"), {"id": uid}
                ).scalar_one()
                == email
            )

        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()
    finally:
        with pg_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        Base.metadata.create_all(bind=pg_engine)


def test_un_solo_arranca_mes_activo_y_borrar_cuenta_pg(db):
    """El índice único parcial impide dos arranca_mes activos y eliminar_usuario borra todo."""
    u1 = Usuario(
        id=uuid4(),
        email=f"u1_s2_{uuid4().hex[:6]}@test.com",
        nombre="Uno",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    u2 = Usuario(
        id=uuid4(),
        email=f"u2_s2_{uuid4().hex[:6]}@test.com",
        nombre="Dos",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    db.add_all([u1, u2])
    db.commit()

    c1 = CobroPersona(
        usuario_id=u1.id,
        forma="mes",
        regla="5",
        arranca_mes=True,
        estado="activo",
    )
    db.add(c1)
    db.commit()

    # Dos activos con arranca_mes=True para la misma persona -> IntegrityError
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(
                CobroPersona(
                    usuario_id=u1.id,
                    forma="mes",
                    regla="12",
                    arranca_mes=True,
                    estado="activo",
                )
            )
            db.flush()

    # Un terminado con arranca_mes=True sí se permite, y un cobro junto con c1 también
    c1_term = CobroPersona(
        usuario_id=u1.id,
        forma="mes",
        regla="12",
        arranca_mes=True,
        estado="terminado",
    )
    c1_parte = CobroPersona(
        usuario_id=u1.id,
        forma="mes",
        regla="10",
        arranca_mes=False,
        estado="activo",
        junto_con_id=c1.id,
    )
    p1 = PatronPersona(
        usuario_id=u1.id,
        tema="cobro",
        clave="ARS|||mes1",
        datos={"moneda": "ARS", "forma": "mes", "huella": "h1", "dia": "2026-12-28"},
        casos=3,
        hasta_fecha=date(2026, 12, 5),
    )
    c2 = CobroPersona(
        usuario_id=u2.id,
        forma="mes",
        regla="5",
        arranca_mes=True,
        estado="activo",
    )
    p2 = PatronPersona(
        usuario_id=u2.id,
        tema="cobro",
        clave="ARS|||mes1",
        datos={"moneda": "ARS", "forma": "mes", "huella": "h2", "dia": "2026-12-28"},
        casos=3,
        hasta_fecha=date(2026, 12, 5),
    )
    db.add_all([c1_term, c1_parte, p1, c2, p2])
    db.commit()

    u1_id, u2_id = u1.id, u2.id
    usuario_service.eliminar_usuario(db, u1, commit=True)

    assert db.scalar(select(Usuario).where(Usuario.id == u1_id)) is None
    assert db.scalar(select(CobroPersona).where(CobroPersona.usuario_id == u1_id)) is None
    assert db.scalar(select(PatronPersona).where(PatronPersona.usuario_id == u1_id)) is None
    assert db.scalar(select(CobroPersona).where(CobroPersona.usuario_id == u2_id)) is not None
    assert db.scalar(select(PatronPersona).where(PatronPersona.usuario_id == u2_id)) is not None
