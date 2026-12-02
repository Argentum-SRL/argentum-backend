"""Tests de la parte J (fase_b2_numeros_bien): editar tarjeta entera recalcula compras abiertas."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
import uuid
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.fecha_resumen_tarjeta import FechaResumenTarjeta
from app.models.grupo_cuotas import GrupoCuotas
from app.models.tarjeta_credito import RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import (
    AuthProvider,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.schemas.tarjeta_credito import TarjetaCreditoCreate, TarjetaCreditoUpdate
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import (
    calendario_tarjeta_service,
    fechas_resumen_service,
    tarjeta_service,
    transaccion_service,
)
from tests.reloj import fijar_hoy


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"


@compiles(PGUUID, "sqlite")
def _compile_pguuid_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture(autouse=True)
def _setup_sqlite_uuid(monkeypatch):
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


@pytest.fixture(name="db", scope="function")
def _db_fixture(monkeypatch):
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
    session = session_local()
    proxy = SimpleNamespace(
        execute=session.execute,
        query=session.query,
        scalar=session.scalar,
        scalars=session.scalars,
        close=lambda: None,
    )
    monkeypatch.setattr("app.core.database.SessionLocal", lambda: proxy)
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def _crear_entorno(db: Session, monkeypatch, hoy: date):
    """Crea usuario, billetera, categoría y tarjeta dia_fijo 24/5 (misma fixture que K6)."""
    fijar_hoy(monkeypatch, hoy)
    usuario = Usuario(
        id=uuid4(),
        nombre="Lucía",
        apellido="Prueba",
        email=f"lucia_j_{uuid4().hex[:8]}@test.com",
        estado=EstadoUsuario.ACTIVO,
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        moneda_principal=Moneda.ARS,
    )
    db.add(usuario)
    db.flush()

    billetera = Billetera(
        id=uuid4(),
        usuario_id=usuario.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
    )
    categoria = Categoria(
        id=uuid4(),
        nombre="Compras",
        tipo=TipoCategoria.EGRESO,
    )
    db.add_all([billetera, categoria])
    db.flush()

    tarjeta = tarjeta_service.crear_tarjeta(
        db,
        usuario.id,
        TarjetaCreditoCreate(
            nombre="Visa Galicia",
            red=RedTarjeta.VISA,
            billetera_id=billetera.id,
            moneda="ARS",
            proximo_cierre=date(2026, 12, 24),
            proximo_vencimiento=date(2027, 1, 5),
        ),
    )
    return usuario, billetera, categoria, tarjeta


def _calendario_meses(tarjeta: TarjetaCredito) -> dict[tuple[int, int], tuple[date, date]]:
    lista = calendario_tarjeta_service.resumenes(
        tarjeta, date(2026, 11, 1), date(2027, 4, 1)
    )
    return {(c.year, c.month): (c, v) for c, v in lista}


def _crear_compra(
    db: Session,
    u_id: uuid.UUID,
    b_id: uuid.UUID,
    cat_id: uuid.UUID,
    t_id: uuid.UUID,
    fecha: date,
    monto: Decimal = Decimal("12000.00"),
    cuotas: int = 1,
    cuota_inicial: int = 1,
    proximo_resumen: bool = False,
) -> tuple[Transaccion, GrupoCuotas, list[Cuota]]:
    tx = transaccion_service.crear_transaccion(
        db,
        u_id,
        TransaccionCreate(
            billetera_id=b_id,
            tarjeta_id=t_id,
            categoria_id=cat_id,
            tipo=TipoTransaccion.EGRESO,
            monto=monto,
            moneda=Moneda.ARS,
            fecha=fecha,
            metodo_pago=MetodoPago.CREDITO,
            info_cuotas=InfoCuotas(
                cantidad_cuotas=cuotas,
                cuota_inicial=cuota_inicial,
                monto_total=monto,
                proximo_resumen=proximo_resumen,
            ),
            descripcion="Compra test J",
        ),
        commit=True,
    )
    grupo = (
        db.query(GrupoCuotas)
        .filter(GrupoCuotas.transaccion_padre_id == tx.id)
        .first()
    )
    assert grupo is not None
    lista_cuotas = (
        db.query(Cuota)
        .filter(Cuota.grupo_id == grupo.id)
        .order_by(Cuota.numero_cuota.asc())
        .all()
    )
    return tx, grupo, lista_cuotas


EDICION_NUEVA = TarjetaCreditoUpdate(
    proximo_cierre=date(2027, 1, 20),
    proximo_vencimiento=date(2027, 2, 4),
)


def test_tj1_compra_en_1_pago_cambia_de_resumen(db: Session, monkeypatch):
    """TJ.1: hoy 23/12, compra 22/12 en 1 pago pasa al resumen que cierra el 20/01/2027."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(db, u.id, b.id, cat.id, tarjeta.id, date(2026, 12, 22))
    assert cuotas[0].fecha_vencimiento == date(2027, 1, 5)

    res = tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)
    cal_nuevo = _calendario_meses(tarjeta)
    _, venc_ene = cal_nuevo[(2027, 1)]
    assert venc_ene == date(2027, 2, 4)

    db.refresh(cuotas[0])
    assert cuotas[0].fecha_vencimiento == venc_ene
    assert cuotas[0].transaccion.fecha == venc_ene
    assert res.cuotas_recalculadas == 1


def test_tj2_compra_18_dic_en_3_cuotas_se_recalcula_entera(db: Session, monkeypatch):
    """TJ.2: hoy 23/12, compra 18/12 en 3 cuotas queda en los vencimientos nuevos dic/ene/feb."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(
        db, u.id, b.id, cat.id, tarjeta.id, date(2026, 12, 18), cuotas=3
    )

    res = tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)
    cal_nuevo = _calendario_meses(tarjeta)
    esperados = [
        cal_nuevo[(2026, 12)][1],
        cal_nuevo[(2027, 1)][1],
        cal_nuevo[(2027, 2)][1],
    ]
    for c in cuotas:
        db.refresh(c)
    assert [c.fecha_vencimiento for c in cuotas] == esperados
    assert [c.transaccion.fecha for c in cuotas] == esperados
    assert res.cuotas_recalculadas == 3


def test_tj3_compra_vieja_con_cuota_1_pagada_solo_j4_en_abiertas(db: Session, monkeypatch):
    """TJ.3: compra 20/11 en 3 cuotas con cuota 1 pagada: 1 intacta, 2 y 3 al día nuevo."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 11, 20))
    _, _, cuotas = _crear_compra(
        db, u.id, b.id, cat.id, tarjeta.id, date(2026, 11, 20), cuotas=3
    )
    venc_c1_original = cuotas[0].fecha_vencimiento
    cuotas[0].pagada = True
    db.commit()

    fijar_hoy(monkeypatch, date(2026, 12, 23))
    res = tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)
    cal_nuevo = _calendario_meses(tarjeta)
    for c in cuotas:
        db.refresh(c)

    assert cuotas[0].fecha_vencimiento == venc_c1_original
    assert cuotas[1].fecha_vencimiento == cal_nuevo[(2026, 12)][1]
    assert cuotas[2].fecha_vencimiento == cal_nuevo[(2027, 1)][1]
    assert res.cuotas_recalculadas == 2


def test_tj4_resumen_cerrado_no_se_toca(db: Session, monkeypatch):
    """TJ.4: hoy 27/12 (cerró el 24/12): compra del 22/12 no se toca (sigue 05/01/2027)."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(db, u.id, b.id, cat.id, tarjeta.id, date(2026, 12, 22))
    assert cuotas[0].fecha_vencimiento == date(2027, 1, 5)

    fijar_hoy(monkeypatch, date(2026, 12, 27))
    res = tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)
    db.refresh(cuotas[0])

    assert cuotas[0].fecha_vencimiento == date(2027, 1, 5)
    assert cuotas[0].transaccion.fecha == date(2027, 1, 5)
    assert res.cuotas_recalculadas == 0


def test_tj5_grupo_cargado_desde_cuota_2_solo_regla_j4(db: Session, monkeypatch):
    """TJ.5: hoy 23/12, grupo cargado desde cuota 2 con compra 22/12 aplica solo J-4."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(
        db,
        u.id,
        b.id,
        cat.id,
        tarjeta.id,
        date(2026, 12, 22),
        cuotas=3,
        cuota_inicial=2,
    )
    # Cuota 1 pagada (anterior), cuota 2 vence en enero 2027, cuota 3 en febrero 2027
    assert cuotas[0].pagada is True
    assert cuotas[1].fecha_vencimiento == date(2027, 1, 5)
    assert cuotas[2].fecha_vencimiento == date(2027, 2, 5)

    res = tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)
    cal_nuevo = _calendario_meses(tarjeta)
    for c in cuotas:
        db.refresh(c)

    # J-4: cuota 2 queda en enero (día nuevo) en vez de saltar a febrero
    assert cuotas[1].fecha_vencimiento == cal_nuevo[(2026, 12)][1]
    assert cuotas[2].fecha_vencimiento == cal_nuevo[(2027, 1)][1]
    assert res.cuotas_recalculadas == 2


def test_tj6_compra_mandada_a_proposito_al_siguiente_solo_j4(db: Session, monkeypatch):
    """TJ.6: hoy 23/12, compra 22/12 con proximo_resumen=True aplica solo J-4."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(
        db,
        u.id,
        b.id,
        cat.id,
        tarjeta.id,
        date(2026, 12, 22),
        cuotas=1,
        proximo_resumen=True,
    )
    cal_viejo = _calendario_meses(tarjeta)
    assert cuotas[0].fecha_vencimiento == cal_viejo[(2027, 1)][1]

    res = tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)
    cal_nuevo = _calendario_meses(tarjeta)
    db.refresh(cuotas[0])

    # Sigue en febrero con el día nuevo (04/02/2027)
    assert cuotas[0].fecha_vencimiento == cal_nuevo[(2027, 1)][1]
    assert res.cuotas_recalculadas == 1


def test_tj7_cuota_pagada_en_resumen_abierto_no_se_toca(db: Session, monkeypatch):
    """TJ.7: cuota pagada en un resumen abierto no se modifica al editar la tarjeta."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(db, u.id, b.id, cat.id, tarjeta.id, date(2026, 12, 22))
    cuotas[0].pagada = True
    db.commit()

    res = tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)
    db.refresh(cuotas[0])

    assert cuotas[0].fecha_vencimiento == date(2027, 1, 5)
    assert res.cuotas_recalculadas == 0


def test_tj8_falla_a_mitad_hace_rollback_completo(db: Session, monkeypatch):
    """TJ.8: si falla el recálculo a mitad de camino, no cambia tarjeta, fechas ni cuotas."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(db, u.id, b.id, cat.id, tarjeta.id, date(2026, 12, 22))

    def _boom(*args, **kwargs):
        raise RuntimeError("Falla forzada TJ.8")

    monkeypatch.setattr(
        fechas_resumen_service, "recalcular_cuotas_cambio_tarjeta", _boom
    )

    with pytest.raises(RuntimeError, match="Falla forzada TJ.8"):
        tarjeta_service.actualizar_tarjeta(db, u.id, tarjeta.id, EDICION_NUEVA)

    db.expire_all()
    tarjeta_bd = db.get(TarjetaCredito, tarjeta.id)
    cuota_bd = db.get(Cuota, cuotas[0].id)
    filas_fechas = (
        db.query(FechaResumenTarjeta)
        .filter(FechaResumenTarjeta.tarjeta_id == tarjeta.id)
        .all()
    )

    assert tarjeta_bd.dia_cierre == 24
    assert tarjeta_bd.dia_vencimiento == 5
    assert cuota_bd.fecha_vencimiento == date(2027, 1, 5)
    assert len(filas_fechas) == 1
    assert filas_fechas[0].fecha_cierre == date(2026, 12, 24)


def test_tj9_ruta_put_tarjeta_caso_tj1(db: Session, monkeypatch):
    """TJ.9: PUT /tarjetas/{id} con el caso TJ.1 devuelve 200 y cuotas_recalculadas=1."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 23))
    _, _, cuotas = _crear_compra(db, u.id, b.id, cat.id, tarjeta.id, date(2026, 12, 22))

    prev_db = app.dependency_overrides.get(get_db)
    prev_user = app.dependency_overrides.get(get_current_user)

    def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: u
    try:
        client = TestClient(app)
        resp = client.put(
            f"/tarjetas/{tarjeta.id}",
            json={
                "proximo_cierre": "2027-01-20",
                "proximo_vencimiento": "2027-02-04",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["cuotas_recalculadas"] == 1
        db.refresh(cuotas[0])
        assert cuotas[0].fecha_vencimiento == date(2027, 2, 4)
    finally:
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = prev_user


def test_tj10_excepciones_resumen_abierto_vs_pagado(db: Session, monkeypatch):
    """TJ.10: al editar la tarjeta entera se borra la excepción abierta y queda la pagada."""
    u, b, cat, tarjeta = _crear_entorno(db, monkeypatch, date(2026, 12, 10))
    cal_inicial = _calendario_meses(tarjeta)
    _, venc_dic = cal_inicial[(2026, 12)]
    _, venc_feb = cal_inicial[(2027, 2)]

    prev_db = app.dependency_overrides.get(get_db)
    prev_user = app.dependency_overrides.get(get_current_user)

    def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: u
    try:
        client = TestClient(app)

        # Excepción K6 en resumen de diciembre 2026 (luego se marcará pagado)
        r_dic = client.post(
            f"/tarjetas/{tarjeta.id}/fechas-resumen",
            json={
                "vencimiento_actual": venc_dic.isoformat(),
                "fecha_cierre": "2026-12-22",
                "fecha_vencimiento": "2027-01-04",
            },
        )
        assert r_dic.status_code == 200

        # Excepción K6 en resumen abierto y sin pago de febrero 2027
        r_feb = client.post(
            f"/tarjetas/{tarjeta.id}/fechas-resumen",
            json={
                "vencimiento_actual": venc_feb.isoformat(),
                "fecha_cierre": "2027-02-22",
                "fecha_vencimiento": "2027-03-04",
            },
        )
        assert r_feb.status_code == 200

        # Marcar como pagado el resumen de diciembre 2026 (vencimiento 04/01/2027)
        db.add(
            Transaccion(
                id=uuid4(),
                usuario_id=u.id,
                billetera_id=b.id,
                tarjeta_id=tarjeta.id,
                categoria_id=cat.id,
                tipo=TipoTransaccion.EGRESO,
                monto=Decimal("10000.00"),
                moneda=Moneda.ARS,
                fecha=date(2026, 12, 10),
                metodo_pago=MetodoPago.DEBITO,
                origen=OrigenTransaccion.MANUAL,
                pago_resumen_vencimiento=date(2027, 1, 4),
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                descripcion="Pago resumen dic 2026",
            )
        )
        db.commit()

        # Editar la tarjeta entera (próximo cierre en enero 2027)
        r_put = client.put(
            f"/tarjetas/{tarjeta.id}",
            json={
                "proximo_cierre": "2027-01-20",
                "proximo_vencimiento": "2027-02-04",
            },
        )
        assert r_put.status_code == 200

        filas = (
            db.query(FechaResumenTarjeta)
            .filter(FechaResumenTarjeta.tarjeta_id == tarjeta.id)
            .order_by(FechaResumenTarjeta.fecha_cierre.asc())
            .all()
        )
        pares = [(f.fecha_cierre, f.fecha_vencimiento) for f in filas]
        # Queda la excepción pagada (dic 2026) y la fila nueva (ene 2027);
        # la excepción abierta sin pago (feb 2027) desaparece.
        assert pares == [
            (date(2026, 12, 22), date(2027, 1, 4)),
            (date(2027, 1, 20), date(2027, 2, 4)),
        ]
    finally:
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = prev_user
