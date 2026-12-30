# -*- coding: utf-8 -*-
"""Pruebas PostgreSQL del paso S6: migración e8a0c2d4f6b9 (ciclo_anterior) y flujo principal."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal as D
import importlib.util
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

from app.core.database import Base
from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.subcategoria import EstadoSubcategoria, Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.schemas.cobros import CobroPatchRequest
from app.services import cobros_persona_service, dias_habiles_service, fin_de_mes_service
from app.services.dashboard_service import get_ciclo_fechas
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy


def _cargar_migracion():
    ruta = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "e8a0c2d4f6b9_usuarios_ciclo_anterior.py"
    )
    spec = importlib.util.spec_from_file_location("mig_e8a0c2d4f6b9", ruta)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _columnas_tabla(conn, tabla: str) -> set[str]:
    filas = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t"
        ),
        {"t": tabla},
    ).fetchall()
    return {f[0] for f in filas}


def _cat_sueldo_pg(db):
    cat = db.execute(
        select(Categoria).where(
            Categoria.nombre == "Trabajo", Categoria.tipo == TipoCategoria.INGRESO
        )
    ).scalar_one_or_none()
    if cat is None:
        cat = Categoria(
            id=uuid4(),
            nombre="Trabajo",
            tipo=TipoCategoria.INGRESO,
            estado=EstadoCategoria.ACTIVA,
        )
        db.add(cat)
        db.flush()
    sub = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == cat.id, Subcategoria.nombre == "Sueldo"
        )
    ).scalar_one_or_none()
    if sub is None:
        sub = Subcategoria(
            id=uuid4(),
            categoria_id=cat.id,
            nombre="Sueldo",
            estado=EstadoSubcategoria.ACTIVA,
        )
        db.add(sub)
        db.flush()
    return cat.id, sub.id


def test_migracion_ciclo_anterior_ida_y_vuelta_pg(pg_engine):
    """Ida y vuelta de e8a0c2d4f6b9 en PostgreSQL sin tocar usuarios existentes."""
    mig = _cargar_migracion()
    try:
        # 1. Partir de create_all y bajar la migración
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert "ciclo_anterior" not in _columnas_tabla(conn, "usuarios")

        # 2. Insertar un usuario existente antes de subir
        uid = uuid4()
        email = f"pg_s6_{uid.hex[:8]}@test.com"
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

        # 3. Subir y verificar columna nueva y usuario intacto
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            assert "ciclo_anterior" in _columnas_tabla(conn, "usuarios")
            fila = conn.execute(
                text("SELECT email, ciclo_anterior FROM usuarios WHERE id = :id"),
                {"id": uid},
            ).one()
            assert fila == (email, None)

        # 4. Bajar y volver a subir: usuario sigue intacto
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert "ciclo_anterior" not in _columnas_tabla(conn, "usuarios")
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


def test_elegir_cuando_cobro_guarda_dia_y_conserva_pasado_pg(db, monkeypatch):
    """Flujo principal en PostgreSQL: día 1 -> cobro el 20 -> mes 20/11..19/12 y pasado quieto."""
    prev_fer = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2030):
        dias_habiles_service._feriados_cache[anio] = [f for f in FERIADOS if f.year == anio]

    try:
        hoy = date(2026, 11, 25)
        fijar_hoy(monkeypatch, hoy)

        u = Usuario(
            id=uuid4(),
            email=f"s6_pg_{uuid4().hex[:8]}@test.com",
            nombre="Flujo",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
            ciclo_tipo=CicloTipo.DIA_FIJO,
            ciclo_valor="1",
        )
        db.add(u)
        db.flush()
        cta = Billetera(
            id=uuid4(),
            usuario_id=u.id,
            nombre="Banco",
            moneda=Moneda.ARS,
            saldo_inicial=D("0"),
            saldo_actual=D("0"),
            estado=EstadoBilletera.ACTIVA,
            tipo_cuenta=TipoCuenta.DIA_A_DIA,
        )
        db.add(cta)
        cat_id, sub_id = _cat_sueldo_pg(db)
        for mes in range(6, 12):
            db.add(
                Transaccion(
                    id=uuid4(),
                    usuario_id=u.id,
                    billetera_id=cta.id,
                    tipo=TipoTransaccion.INGRESO,
                    monto=D("1000000"),
                    moneda=Moneda.ARS,
                    fecha=date(2026, mes, 20),
                    descripcion="Sueldo",
                    categoria_id=cat_id,
                    subcategoria_id=sub_id,
                    metodo_pago=MetodoPago.TRANSFERENCIA,
                    origen=OrigenTransaccion.MANUAL,
                    estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                )
            )
        db.commit()

        cobro = cobros_persona_service.obtener_cobros(db, u, hoy=hoy).cobros[0]
        cobros_persona_service.editar_cobro(
            db, u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
        )
        db.refresh(u)

        assert u.ciclo_tipo == CicloTipo.DIA_FIJO
        assert u.ciclo_valor == "20"
        assert u.ciclo_anterior == "dia_fijo|1|"
        assert get_ciclo_fechas(u, hoy) == (date(2026, 11, 20), date(2026, 12, 19))
        assert get_ciclo_fechas(u, date(2026, 11, 15)) == (
            date(2026, 11, 1),
            date(2026, 11, 19),
        )
        assert get_ciclo_fechas(u, date(2026, 10, 15)) == (
            date(2026, 10, 1),
            date(2026, 10, 31),
        )
        fdm = fin_de_mes_service.calcular_fin_de_mes(db, u, hoy=hoy)
        assert fdm.fin_ciclo == date(2026, 12, 19)
        assert fdm.ingreso_esperado == D("0")
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(prev_fer)
