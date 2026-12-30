"""Pruebas PostgreSQL del paso S4: migración d7f9b1c3e5a8 y concurrencia de preguntas."""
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
from app.models.cobro_persona import CobroPersona
from app.models.respuesta_cobro import RespuestaCobro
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
from app.schemas.cobros import CobroDichoIn, CobrosFormaRequest, RespuestaPreguntaIn
from app.services import cobros_persona_service, preguntas_cobro_service
from tests.reloj import fijar_hoy


def _cargar_migracion():
    ruta = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "d7f9b1c3e5a8_respuestas_cobro.py"
    )
    spec = importlib.util.spec_from_file_location("mig_d7f9b1c3e5a8", ruta)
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


def test_migracion_respuestas_cobro_ida_vuelta_ida_pg(pg_engine):
    """Ida, vuelta e ida de d7f9b1c3e5a8 en PostgreSQL con RLS, columna y valor de enum."""
    mig = _cargar_migracion()
    try:
        # 1. Partir de create_all y bajar la migración
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.downgrade()

        with pg_engine.connect() as conn:
            assert "respuestas_cobro" not in _tablas_public(conn)
            assert "preguntas_cobro_activo" not in _columnas_tabla(
                conn, "configuracion_notificaciones"
            )

        # 2. Insertar un usuario antes de subir
        uid = uuid4()
        email = f"pg_s4_{uid.hex[:8]}@test.com"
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

        # 3. Subir y verificar tabla, columnas, RLS, columna de config y valor del enum
        with pg_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

        with pg_engine.connect() as conn:
            assert "respuestas_cobro" in _tablas_public(conn)
            assert _columnas_tabla(conn, "respuestas_cobro") == {
                "id",
                "usuario_id",
                "tipo",
                "clave",
                "respuesta",
                "preguntada_en",
                "respondida_en",
                "volver_a_preguntar",
            }
            assert "preguntas_cobro_activo" in _columnas_tabla(
                conn, "configuracion_notificaciones"
            )
            rls = conn.execute(
                text(
                    "SELECT relrowsecurity FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = 'respuestas_cobro'"
                )
            ).scalar_one()
            assert rls is True

            enum_vals = {
                f[0]
                for f in conn.execute(
                    text(
                        "SELECT e.enumlabel FROM pg_enum e "
                        "JOIN pg_type t ON t.oid = e.enumtypid "
                        "WHERE t.typname = 'tipo_notificacion_sa_enum'"
                    )
                ).fetchall()
            }
            assert "PREGUNTA_COBRO" in enum_vals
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
            assert "respuestas_cobro" not in _tablas_public(conn)
            assert "preguntas_cobro_activo" not in _columnas_tabla(
                conn, "configuracion_notificaciones"
            )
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

        with pg_engine.connect() as conn:
            assert "respuestas_cobro" in _tablas_public(conn)
            assert "preguntas_cobro_activo" in _columnas_tabla(
                conn, "configuracion_notificaciones"
            )
    finally:
        with pg_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        Base.metadata.create_all(bind=pg_engine)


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


def _usuario_con_pendiente_pg(SessionTesting, monkeypatch):
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    db = SessionTesting()
    try:
        u = Usuario(
            id=uuid4(),
            email=f"conc_s4_{uuid4().hex[:8]}@test.com",
            nombre="Concurrencia",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
            ciclo_tipo=CicloTipo.DIA_FIJO,
            ciclo_valor="1",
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
        cat_id, sub_id = _cat_sueldo_pg(db)
        for mes in (7, 8, 9, 10, 11):
            db.add(
                Transaccion(
                    id=uuid4(),
                    usuario_id=u.id,
                    billetera_id=b.id,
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
                cobros=[CobroDichoIn(forma="mes", regla="5")],
                mes="siempre",
            ),
            hoy=date(2026, 11, 20),
        )
        return u.id
    finally:
        db.close()


def test_dos_pedidos_concurrentes_dejan_una_fila_y_dos_respuestas_aplican_una_pg(
    SessionTesting, monkeypatch
):
    """Dos obtener_pregunta a la vez dejan una fila; dos responder a la vez aplican una."""
    uid = _usuario_con_pendiente_pg(SessionTesting, monkeypatch)
    hoy = date(2026, 12, 8)
    fijar_hoy(monkeypatch, hoy)

    # 1. Dos pedidos simultáneos de obtener_pregunta -> una sola fila y mismo id
    barrera_get = threading.Barrier(2)
    resultados_get = []
    errores_get: list[Exception] = []

    def _pedir():
        ses = SessionTesting()
        try:
            u = ses.get(Usuario, uid)
            assert u is not None
            barrera_get.wait(timeout=10)
            preg = preguntas_cobro_service.obtener_pregunta(ses, u, hoy=hoy)
            resultados_get.append(preg.id if preg is not None else None)
        except Exception as exc:
            errores_get.append(exc)
        finally:
            ses.close()

    h1 = threading.Thread(target=_pedir)
    h2 = threading.Thread(target=_pedir)
    h1.start()
    h2.start()
    h1.join(timeout=30)
    h2.join(timeout=30)
    assert errores_get == []
    assert len(resultados_get) == 2
    assert resultados_get[0] is not None and resultados_get[0] == resultados_get[1]

    db_v = SessionTesting()
    try:
        filas = (
            db_v.execute(
                select(RespuestaCobro).where(RespuestaCobro.usuario_id == uid)
            )
            .scalars()
            .all()
        )
        assert len(filas) == 1
        pregunta_id = filas[0].id
    finally:
        db_v.close()

    # 2. Dos respuestas simultáneas ('ya_no') -> aplican una sola vez sin error
    barrera_post = threading.Barrier(2)
    errores_post: list[Exception] = []
    llamadas_editar = 0
    candado = threading.Lock()
    orig_editar = cobros_persona_service.editar_cobro

    def _spy_editar(*args, **kwargs):
        nonlocal llamadas_editar
        with candado:
            llamadas_editar += 1
        return orig_editar(*args, **kwargs)

    monkeypatch.setattr(cobros_persona_service, "editar_cobro", _spy_editar)

    def _responder():
        ses = SessionTesting()
        try:
            u = ses.get(Usuario, uid)
            assert u is not None
            barrera_post.wait(timeout=10)
            preguntas_cobro_service.responder(
                ses, u, pregunta_id, RespuestaPreguntaIn(respuesta="ya_no"), hoy=hoy
            )
        except Exception as exc:
            errores_post.append(exc)
        finally:
            ses.close()

    t1 = threading.Thread(target=_responder)
    t2 = threading.Thread(target=_responder)
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert errores_post == []
    assert llamadas_editar == 1

    db_v2 = SessionTesting()
    try:
        fila_final = db_v2.get(RespuestaCobro, pregunta_id)
        assert fila_final is not None and fila_final.respuesta == "ya_no"
        cobro = (
            db_v2.execute(
                select(CobroPersona).where(CobroPersona.usuario_id == uid)
            )
            .scalars()
            .one()
        )
        assert cobro.estado == "terminado"
    finally:
        db_v2.close()
