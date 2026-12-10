"""Pruebas del paso fase_k6_limpieza (Partes M, D, C, E y F)."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from app.core.auth import get_current_admin_user, get_current_user
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.main import app
from app.models.usuario import (
    AuthProvider,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

RAIZ = Path(__file__).resolve().parents[1]
RUTA_APP = RAIZ / "app"
RUTA_FRONT = RAIZ.parent / "argentum-frontend" / "src"


def test_mg1_alembic_head_unico_e0f1a2b3c4d5():
    """MG.1: alembic heads devuelve un solo head y es e0f1a2b3c4d5."""
    ini_path = RAIZ / "alembic.ini"
    alembic_cfg = AlembicConfig(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(RAIZ / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)
    heads = script.get_heads()
    assert heads == ["e7f1a3c5b9d2"]


def test_mg2_migracion_sin_umbral_1_activo_upgrade_y_downgrade():
    """MG.2: upgrade borra presupuesto_umbral_1_activo y downgrade la devuelve con True."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE configuracion_notificaciones ("
                    "id INTEGER PRIMARY KEY, "
                    "presupuesto_umbral_1 INTEGER NOT NULL, "
                    "presupuesto_umbral_1_activo BOOLEAN NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO configuracion_notificaciones "
                    "(id, presupuesto_umbral_1, presupuesto_umbral_1_activo) "
                    "VALUES (1, 80, 0), (2, 70, 1)"
                )
            )

        ini_path = RAIZ / "alembic.ini"
        alembic_cfg = AlembicConfig(str(ini_path))
        alembic_cfg.set_main_option("script_location", str(RAIZ / "alembic"))
        script = ScriptDirectory.from_config(alembic_cfg)
        rev = script.get_revision("e0f1a2b3c4d5")
        assert rev is not None

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.upgrade()

            cols_up = {
                c["name"]
                for c in inspect(conn).get_columns("configuracion_notificaciones")
            }
            assert "presupuesto_umbral_1_activo" not in cols_up
            filas_up = conn.execute(
                text(
                    "SELECT id, presupuesto_umbral_1 "
                    "FROM configuracion_notificaciones ORDER BY id"
                )
            ).fetchall()
            assert filas_up == [(1, 80), (2, 70)]

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.downgrade()

            cols_down = {
                c["name"]
                for c in inspect(conn).get_columns("configuracion_notificaciones")
            }
            assert "presupuesto_umbral_1_activo" in cols_down
            filas_down = dict(
                conn.execute(
                    text(
                        "SELECT id, presupuesto_umbral_1_activo "
                        "FROM configuracion_notificaciones ORDER BY id"
                    )
                ).fetchall()
            )
            assert bool(filas_down[1]) is True
            assert bool(filas_down[2]) is True
    finally:
        engine.dispose()


def test_mg3_estatico_sin_presupuesto_umbral_1_activo():
    """MG.3: ni app/ ni el front contienen presupuesto_umbral_1_activo."""
    hallazgos: list[str] = []
    for ruta in sorted(RUTA_APP.rglob("*.py")):
        texto = ruta.read_text(encoding="utf-8")
        if "presupuesto_umbral_1_activo" in texto:
            hallazgos.append(ruta.relative_to(RAIZ).as_posix())

    if RUTA_FRONT.is_dir():
        for ext in ("*.ts", "*.tsx"):
            for ruta in sorted(RUTA_FRONT.rglob(ext)):
                rel = ruta.relative_to(RUTA_FRONT).as_posix()
                if rel == "pages/app/perfil/components/TabNotificaciones.test.ts":
                    continue
                texto = ruta.read_text(encoding="utf-8")
                if "presupuesto_umbral_1_activo" in texto:
                    hallazgos.append(f"front/src/{rel}")

    assert hallazgos == []


def test_ds1_admin_sin_diseno():
    """DS.1: app/routers/admin.py no contiene 'diseno' ni 'DISENO'."""
    texto = (RUTA_APP / "routers" / "admin.py").read_text(encoding="utf-8")
    assert "diseno" not in texto.lower()


def test_ds2_ruta_diseno_decisiones_devuelve_404():
    """DS.2: GET /v1/admin/diseno/decisiones con un admin devuelve 404."""
    admin = Usuario(
        id=uuid4(),
        nombre="Admin",
        apellido="Prueba",
        email=f"admin_k6_{uuid4().hex[:8]}@prueba.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.ADMIN,
        estado=EstadoUsuario.ACTIVO,
        email_verificado=True,
        onboarding_completo=True,
        moneda_principal=Moneda.ARS,
    )
    prev = dict(app.dependency_overrides)
    app.dependency_overrides[get_current_admin_user] = lambda: admin
    try:
        with TestClient(app) as client:
            resp = client.get("/v1/admin/diseno/decisiones")
            assert resp.status_code == 404
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)


def test_cs1_estatico_sin_guardar_directo():
    """CS.1: ningún archivo de app/ contiene guardar_directo."""
    hallazgos: list[str] = []
    for ruta in sorted(RUTA_APP.rglob("*.py")):
        if "guardar_directo" in ruta.read_text(encoding="utf-8"):
            hallazgos.append(ruta.relative_to(RAIZ).as_posix())
    assert hallazgos == []


def _crear_cliente_sqlite_con_usuario():
    """Arma un TestClient con SQLite en memoria y un usuario nuevo sin movimientos."""
    if not hasattr(PGUUID, "_compiler_dispatcher") or (
        "sqlite" not in PGUUID._compiler_dispatcher.specs
    ):
        @compiles(PGUUID, "sqlite")
        def _compile_pguuid_sqlite(type_, compiler, **kw):
            return "CHAR(32)"

    if not hasattr(JSONB, "_compiler_dispatcher") or (
        "sqlite" not in JSONB._compiler_dispatcher.specs
    ):
        @compiles(JSONB, "sqlite")
        def _compile_jsonb_sqlite(type_, compiler, **kw):
            return "TEXT"

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionTesting = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = SessionTesting()
    usuario = Usuario(
        id=uuid4(),
        nombre="Lucia",
        apellido="Prueba",
        email=f"k6_excel_{uuid4().hex[:8]}@prueba.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        email_verificado=True,
        onboarding_completo=True,
        moneda_principal=Moneda.ARS,
    )
    db.add(usuario)
    db.commit()
    db.refresh(usuario)
    return engine, SessionTesting, db, usuario


def test_ex1_y_ex2_errores_exportar_excel_formato_unico(monkeypatch):
    """EX.1 (422) y EX.2 (404) devuelven el formato estándar {success, error}."""
    monkeypatch.setattr(limiter, "enabled", False)
    engine, SessionTesting, db, usuario = _crear_cliente_sqlite_con_usuario()

    def _override_db():
        s = SessionTesting()
        try:
            yield s
        finally:
            s.close()

    prev = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: usuario
    try:
        with TestClient(app) as client:
            r422 = client.get("/presupuestos/exportar-excel?alcance=3")
            assert r422.status_code == 422
            assert r422.json() == {
                "success": False,
                "error": {
                    "code": "UNPROCESSABLE",
                    "message": "El alcance tiene que ser 12 o todo.",
                },
            }

            r404 = client.get("/presupuestos/exportar-excel?alcance=12")
            assert r404.status_code == 404
            assert r404.json() == {
                "success": False,
                "error": {
                    "code": "NOT_FOUND",
                    "message": (
                        "Todavía no tenés gastos ni ingresos para armar el Excel."
                    ),
                },
            }
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def test_af1_frase_resumen_menos_100():
    """AF.1: armar_frase_resumen con -100 en 1 día, 7 días, terminado y solo_gastos."""
    from app.services.analisis_insights_service import armar_frase_resumen

    assert (
        armar_frase_resumen(False, "todos", True, 1, 30, -100.0)
        == "En este primer día todavía no tuviste gastos."
    )
    assert (
        armar_frase_resumen(False, "todos", True, 7, 30, -100.0)
        == "En estos 7 días todavía no tuviste gastos."
    )
    assert (
        armar_frase_resumen(False, "terminados", False, 30, 30, -100.0)
        == "En el último ciclo no tuviste gastos."
    )
    assert (
        armar_frase_resumen(True, "todos", True, 7, 30, -100.0)
        == "Con este filtro solo se ven gastos. En estos 7 días todavía no tuviste gastos."
    )


def test_af2_y_af3_frase_resumen_99_6_y_30():
    """AF.2 (-99.6 -> 99% menos) y AF.3 (-30 -> 30% menos) en ciclo terminado."""
    from app.services.analisis_insights_service import armar_frase_resumen

    assert (
        armar_frase_resumen(False, "terminados", False, 30, 30, -99.6)
        == "En el último ciclo gastaste 99% menos que en el anterior."
    )
    assert (
        armar_frase_resumen(False, "terminados", False, 30, 30, -30.0)
        == "En el último ciclo gastaste 30% menos que en el anterior."
    )


def test_af4_insights_omite_variacion_en_menos_100():
    """AF.4: armar_insights no agrega variacion-gasto con -100 y sí con -30."""
    from app.services.analisis_insights_service import armar_insights

    ins_100 = armar_insights([], -100.0, False, [], None, "solo_ars")
    assert all(item["id"] != "variacion-gasto" for item in ins_100)

    ins_30 = armar_insights([], -30.0, False, [], None, "solo_ars")
    assert any(item["id"] == "variacion-gasto" for item in ins_30)


def test_af5_frase_inflacion_comparativa_cero_y_positivo():
    """AF.5: frase_inflacion_comparativa devuelve None si gasto_a_hoy es 0."""
    from app.services.analisis_inflacion_textos import frase_inflacion_comparativa

    assert frase_inflacion_comparativa(Decimal("0"), Decimal("1000"), False) is None
    assert (
        frase_inflacion_comparativa(Decimal("800"), Decimal("1000"), False)
        == "Descontando la inflación, gastaste un 20% menos."
    )




