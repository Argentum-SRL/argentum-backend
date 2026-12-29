"""Pruebas PostgreSQL del paso S3: migración c6e8a0b2d4f7, concurrencia y ON DELETE SET NULL."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal as D
import importlib.util
from pathlib import Path
import threading
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

from app.core.database import Base
from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.inicio_mes import InicioMes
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
from app.schemas.cobros import CobroDichoIn, CobrosFormaRequest
from app.schemas.transaccion import TransaccionCreate
from app.services import cobros_persona_service, transaccion_service
from tests.reloj import fijar_hoy


def _cargar_migracion():
    ruta = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "c6e8a0b2d4f7_inicios_mes.py"
    )
    spec = importlib.util.spec_from_file_location("mig_c6e8a0b2d4f7", ruta)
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


def test_migracion_inicios_mes_ida_y_vuelta_pg(pg_engine):
    """Ida y vuelta de c6e8a0b2d4f7 en PostgreSQL sin tocar usuarios, con RLS e índice parcial."""
    mig = _cargar_migracion()
    try:
        # 1. Partir de create_all y bajar la migración
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert "inicios_mes" not in _tablas_public(conn)

        # 2. Insertar un usuario existente antes de subir
        uid = uuid4()
        email = f"pg_s3_{uid.hex[:8]}@test.com"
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

        # 3. Subir y verificar tabla, columnas, RLS, índice parcial y usuario intacto
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            assert "inicios_mes" in _tablas_public(conn)
            assert _columnas_tabla(conn, "inicios_mes") == {
                "id",
                "usuario_id",
                "fecha",
                "origen",
                "transaccion_id",
                "creado_en",
            }
            rls = conn.execute(
                text(
                    "SELECT relrowsecurity FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = 'inicios_mes'"
                )
            ).scalar_one()
            assert rls is True

            idx_tx = conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'inicios_mes' "
                    "AND indexname = 'ix_inicios_mes_transaccion_id'"
                )
            ).scalar_one_or_none()
            assert idx_tx == "ix_inicios_mes_transaccion_id"

            assert (
                conn.execute(
                    text("SELECT email FROM usuarios WHERE id = :id"), {"id": uid}
                ).scalar_one()
                == email
            )

        # 4. Bajar y volver a subir: usuario sigue intacto
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert "inicios_mes" not in _tablas_public(conn)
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


def _cat_sueldo_pg(db):
    cat = db.execute(
        select(Categoria).where(Categoria.nombre == "Trabajo", Categoria.tipo == TipoCategoria.INGRESO)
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


def test_dos_altas_concurrentes_dejan_una_sola_fila_pg(SessionTesting, monkeypatch):
    """Dos pedidos simultáneos del mismo cobro se serializan y dejan una sola fila."""
    fijar_hoy(monkeypatch, date(2026, 12, 10))
    db = SessionTesting()
    try:
        u = Usuario(
            id=uuid4(),
            email=f"conc_s3_{uuid4().hex[:8]}@test.com",
            nombre="Concurrencia",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
            ciclo_tipo=CicloTipo.DIA_FIJO,
            ciclo_valor="5",
        )
        db.add(u)
        db.flush()
        b1 = Billetera(
            id=uuid4(),
            usuario_id=u.id,
            nombre="Banco 1",
            moneda=Moneda.ARS,
            saldo_inicial=D("0"),
            saldo_actual=D("0"),
            estado=EstadoBilletera.ACTIVA,
            tipo_cuenta=TipoCuenta.DIA_A_DIA,
        )
        b2 = Billetera(
            id=uuid4(),
            usuario_id=u.id,
            nombre="Banco 2",
            moneda=Moneda.ARS,
            saldo_inicial=D("0"),
            saldo_actual=D("0"),
            estado=EstadoBilletera.ACTIVA,
            tipo_cuenta=TipoCuenta.DIA_A_DIA,
        )
        db.add_all([b1, b2])
        cat_id, sub_id = _cat_sueldo_pg(db)
        for mes in (9, 10, 11, 12):
            db.add(
                Transaccion(
                    id=uuid4(),
                    usuario_id=u.id,
                    billetera_id=b1.id,
                    tipo=TipoTransaccion.INGRESO,
                    monto=D("1000000"),
                    moneda=Moneda.ARS,
                    fecha=date(2026, mes, 5),
                    descripcion="Sueldo",
                    categoria_id=cat_id,
                    subcategoria_id=sub_id,
                    metodo_pago=MetodoPago.TRANSFERENCIA,
                    origen=OrigenTransaccion.MANUAL,
                    estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                )
            )
        db.commit()
        cobros_persona_service.guardar_forma(
            db,
            u,
            CobrosFormaRequest(
                cobros=[CobroDichoIn(forma="mes", regla="5", arranca_mes=True)],
                mes="cuando_cobro",
            ),
            hoy=date(2026, 12, 10),
        )
        uid, b1_id, b2_id = u.id, b1.id, b2.id
    finally:
        db.close()

    fijar_hoy(monkeypatch, date(2027, 1, 8))
    barrera = threading.Barrier(2)
    errores: list[Exception] = []

    def _cargar(billetera_id):
        ses = SessionTesting()
        try:
            barrera.wait(timeout=10)
            transaccion_service.crear_transaccion(
                ses,
                uid,
                TransaccionCreate(
                    tipo=TipoTransaccion.INGRESO,
                    monto=D("1000000"),
                    moneda=Moneda.ARS,
                    fecha=date(2027, 1, 8),
                    descripcion="Sueldo enero",
                    categoria_id=cat_id,
                    subcategoria_id=sub_id,
                    billetera_id=billetera_id,
                    metodo_pago=MetodoPago.TRANSFERENCIA,
                ),
            )
        except Exception as exc:
            errores.append(exc)
        finally:
            ses.close()

    h1 = threading.Thread(target=_cargar, args=(b1_id,))
    h2 = threading.Thread(target=_cargar, args=(b2_id,))
    h1.start()
    h2.start()
    h1.join(timeout=30)
    h2.join(timeout=30)
    assert errores == []

    db_verif = SessionTesting()
    try:
        filas = (
            db_verif.execute(
                select(InicioMes)
                .where(InicioMes.usuario_id == uid)
                .order_by(InicioMes.fecha.asc())
            )
            .scalars()
            .all()
        )
        assert [(f.fecha, f.origen) for f in filas] == [
            (date(2026, 12, 5), "cobro"),
            (date(2027, 1, 8), "cobro"),
        ]
    finally:
        db_verif.close()


def test_borrar_movimiento_deja_transaccion_id_en_null_pg(db):
    """ON DELETE SET NULL en transaccion_id conserva la fila cuando se borra la transacción."""
    u = Usuario(
        id=uuid4(),
        email=f"setnull_s3_{uuid4().hex[:8]}@test.com",
        nombre="SetNull",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    db.add(u)
    db.flush()
    b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Banco",
        moneda=Moneda.ARS,
        saldo_inicial=D("0"),
        saldo_actual=D("0"),
        estado=EstadoBilletera.ACTIVA,
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
    )
    db.add(b)
    db.flush()
    tx = Transaccion(
        id=uuid4(),
        usuario_id=u.id,
        billetera_id=b.id,
        tipo=TipoTransaccion.INGRESO,
        monto=D("1000000"),
        moneda=Moneda.ARS,
        fecha=date(2026, 12, 4),
        descripcion="Sueldo",
        metodo_pago=MetodoPago.TRANSFERENCIA,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    db.add(tx)
    db.flush()
    ini = InicioMes(
        id=uuid4(),
        usuario_id=u.id,
        fecha=date(2026, 12, 4),
        origen="cobro",
        transaccion_id=tx.id,
    )
    db.add(ini)
    db.commit()

    ini_id, tx_id = ini.id, tx.id
    db.execute(text("DELETE FROM transacciones WHERE id = :id"), {"id": tx_id})
    db.commit()

    db.expire_all()
    fila = db.get(InicioMes, ini_id)
    assert fila is not None
    assert fila.transaccion_id is None
