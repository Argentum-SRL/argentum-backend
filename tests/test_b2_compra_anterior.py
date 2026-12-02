"""Pruebas backend de Parte Z (Z-5 próximo vencimiento no hábil y Z-7 compra anterior)."""
from __future__ import annotations

import sqlite3
import uuid
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from dateutil.relativedelta import relativedelta
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.main import app
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.tarjeta_credito import RedTarjeta, TarjetaCredito
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.services import calendario_tarjeta_service
from tests.reloj import fijar_hoy


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"


@compiles(PGUUID, "sqlite")
def _compile_pguuid_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture(autouse=True)
def _setup_sqlite(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    orig_uuid_processor = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        proc = orig_uuid_processor(self, dialect)
        if proc is None:
            return None

        def _process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return _process

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    yield


@pytest.fixture()
def entorno(monkeypatch):
    from types import SimpleNamespace

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _do_connect(dbapi_connection, _connection_record):
        def _sqlite_translate(val, from_chars, to_chars):
            if val is None:
                return None
            return str(val).translate(str.maketrans(from_chars, to_chars))

        dbapi_connection.create_function("translate", 3, _sqlite_translate)

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_local()
    proxy = SimpleNamespace(
        execute=db.execute,
        query=db.query,
        scalar=db.scalar,
        scalars=db.scalars,
        close=lambda: None,
    )
    monkeypatch.setattr("app.core.database.SessionLocal", lambda: proxy)

    usr = Usuario(
        id=uuid4(),
        email="z_cuotas@argentum.app",
        nombre="Lucia",
        apellido="Prueba",
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db.add(usr)
    db.flush()

    billetera = Billetera(
        id=uuid4(),
        usuario_id=usr.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
    )
    categoria = Categoria(
        id=uuid4(),
        nombre="Tecnología",
        tipo=TipoCategoria.EGRESO,
    )
    db.add_all([billetera, categoria])
    db.flush()

    # Cierre 24, vencimiento día 5: en diciembre 2026 el 05/12/2026 es SÁBADO (no hábil).
    tarjeta = TarjetaCredito(
        id=uuid4(),
        usuario_id=usr.id,
        billetera_id=billetera.id,
        nombre="Visa Galicia",
        red=RedTarjeta.VISA,
        dia_cierre=24,
        dia_vencimiento=5,
        regla_cierre="dia_fijo",
        dias_hasta_vencimiento=11,
        moneda=Moneda.ARS,
    )
    db.add(tarjeta)
    db.commit()

    def _override_db():
        yield db

    prev_db = app.dependency_overrides.get(get_db)
    prev_user = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: usr

    try:
        with TestClient(app) as client:
            yield db, client, usr, billetera, categoria, tarjeta
    finally:
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = prev_user
        db.close()
        engine.dispose()


def test_z5_proximo_vencimiento_web_coincide_con_cuota_actual_en_dia_no_habil(
    entorno, monkeypatch
):
    """Z-5: Con vencimiento cayendo en sábado (05/12/2026), GET /tarjetas y la cuota coinciden."""
    db, client, _usr, billetera, categoria, tarjeta = entorno
    hoy = date(2026, 12, 1)
    fijar_hoy(monkeypatch, hoy)

    # Confirmamos que el día 5 de diciembre de 2026 es sábado (weekday == 5)
    assert date(2026, 12, 5).weekday() == 5

    res_t = client.get("/tarjetas")
    assert res_t.status_code == 200
    prox_web = date.fromisoformat(res_t.json()[0]["proximo_vencimiento"])
    prox_cal = calendario_tarjeta_service.vencimiento_proximo(tarjeta, hoy)
    assert prox_web == prox_cal

    res_tx = client.post(
        "/transacciones",
        json={
            "tipo": "egreso",
            "monto": "60000.00",
            "moneda": "ARS",
            "fecha": "2026-09-10",
            "descripcion": "Auriculares",
            "categoria_id": str(categoria.id),
            "metodo_pago": "credito",
            "billetera_id": str(billetera.id),
            "tarjeta_id": str(tarjeta.id),
            "es_en_cuotas": True,
            "info_cuotas": {
                "cantidad_cuotas": 6,
                "cuota_inicial": 3,
                "tiene_interes": False,
                "monto_total": "60000.00",
            },
        },
    )
    assert res_tx.status_code == 201, res_tx.text

    grupo = db.query(GrupoCuotas).first()
    assert grupo is not None
    cuotas = sorted(
        db.query(Cuota).filter(Cuota.grupo_id == grupo.id).all(),
        key=lambda c: c.numero_cuota,
    )
    assert len(cuotas) == 6
    assert cuotas[2].fecha_vencimiento == prox_web == prox_cal


def test_z7_compra_anterior_6_cuotas_desde_cuota_3_por_ruta_real(entorno, monkeypatch):
    """Z-7: 6 cuotas con cuota_inicial=3 -> 1 y 2 pagadas, 3 en vencimiento_proximo."""
    db, client, _usr, billetera, categoria, tarjeta = entorno
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)

    fecha_compra = hoy - relativedelta(months=3)
    res = client.post(
        "/transacciones",
        json={
            "tipo": "egreso",
            "monto": "120000.00",
            "moneda": "ARS",
            "fecha": fecha_compra.isoformat(),
            "descripcion": "Monitor",
            "categoria_id": str(categoria.id),
            "metodo_pago": "credito",
            "billetera_id": str(billetera.id),
            "tarjeta_id": str(tarjeta.id),
            "es_en_cuotas": True,
            "info_cuotas": {
                "cantidad_cuotas": 6,
                "cuota_inicial": 3,
                "tiene_interes": False,
                "monto_total": "60000.00",
            },
        },
    )
    assert res.status_code == 201, res.text

    grupo = db.query(GrupoCuotas).first()
    assert grupo is not None
    cuotas = sorted(
        db.query(Cuota).filter(Cuota.grupo_id == grupo.id).all(),
        key=lambda c: c.numero_cuota,
    )
    assert len(cuotas) == 6

    # Cuotas 1 y 2 marcadas como pagadas; 3 a 6 impagas
    assert [c.pagada for c in cuotas] == [True, True, False, False, False, False]

    # Cuota 3 en vencimiento_proximo(tarjeta, hoy) y 4..6 mes a mes según calendario
    prox = calendario_tarjeta_service.vencimiento_proximo(tarjeta, hoy)
    resumenes_fut = calendario_tarjeta_service.resumenes(
        tarjeta,
        date(prox.year, prox.month, 1) - relativedelta(months=2),
        date(prox.year, prox.month, 1) + relativedelta(months=6),
    )
    vencs = [v for _, v in resumenes_fut]
    idx_prox = vencs.index(prox)

    assert cuotas[2].fecha_vencimiento == prox
    assert cuotas[3].fecha_vencimiento == vencs[idx_prox + 1]
    assert cuotas[4].fecha_vencimiento == vencs[idx_prox + 2]
    assert cuotas[5].fecha_vencimiento == vencs[idx_prox + 3]
