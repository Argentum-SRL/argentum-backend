"""
Pruebas de la Parte T (cambiar fechas de un solo resumen de tarjeta):
FR.1 a FR.12.
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.core.reglas_texto_web import problemas_texto_web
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
from app.schemas.tarjeta_credito import TarjetaCreditoCreate
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import (
    calendario_tarjeta_service,
    fechas_resumen_service,
    tarjeta_service,
    transaccion_service,
)
from tests.reloj import fijar_hoy

HOY_FIJO = date(2026, 12, 10)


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
            table = str.maketrans(from_chars, to_chars)
            return str(val).translate(table)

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


@pytest.fixture(name="entorno")
def _entorno_fixture(db: Session, monkeypatch):
    """Crea usuario, billetera, categoría y tarjeta dia_fijo 24/5 con hoy fijo."""
    fijar_hoy(monkeypatch, HOY_FIJO)
    usuario = Usuario(
        id=uuid4(),
        nombre="Lucía",
        apellido="Prueba",
        email=f"lucia_{uuid4().hex[:8]}@test.com",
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
    db.add(billetera)
    db.add(categoria)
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


def _fechas_calendario(tarjeta: TarjetaCredito) -> dict[str, tuple[date, date]]:
    """Lee las fechas reales del calendario para nov-2026 a mar-2027."""
    lista = calendario_tarjeta_service.resumenes(
        tarjeta, date(2026, 11, 1), date(2027, 3, 1)
    )
    por_mes = {(c.year, c.month): (c, v) for c, v in lista}
    return {
        "nov": por_mes[(2026, 11)],
        "dic": por_mes[(2026, 12)],
        "ene": por_mes[(2027, 1)],
        "feb": por_mes[(2027, 2)],
        "mar": por_mes[(2027, 3)],
    }


def _crear_compra_tarjeta(
    db: Session,
    usuario_id: uuid.UUID,
    billetera_id: uuid.UUID,
    categoria_id: uuid.UUID,
    tarjeta_id: uuid.UUID,
    fecha: date,
    monto: Decimal,
    descripcion: str,
    cuotas: int = 1,
    cuota_inicial: int = 1,
    proximo_resumen: bool = False,
) -> tuple[Transaccion, GrupoCuotas, list[Cuota]]:
    tx_padre = transaccion_service.crear_transaccion(
        db,
        usuario_id,
        TransaccionCreate(
            billetera_id=billetera_id,
            tarjeta_id=tarjeta_id,
            categoria_id=categoria_id,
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
            descripcion=descripcion,
        ),
        commit=True,
    )
    grupo = (
        db.query(GrupoCuotas)
        .filter(GrupoCuotas.transaccion_padre_id == tx_padre.id)
        .first()
    )
    lista_cuotas = (
        db.query(Cuota)
        .filter(Cuota.grupo_id == grupo.id)
        .order_by(Cuota.numero_cuota)
        .all()
    )
    return tx_padre, grupo, lista_cuotas


def test_fr1_cierre_mas_temprano_mueve_compras_y_cuotas(db: Session, entorno):
    """FR.1: adelantar cierre a 21/12 y vencimiento a 04/01 reubica cuotas y cuenta 3."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vd = fechas["dic"]
    _, ve = fechas["ene"]
    nuevo_venc = date(2027, 1, 4)

    # 1. Compra en 1 pago del 22/12 (hoy en diciembre -> pasa a enero VE)
    _, _, cuotas_22 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 22), Decimal("15000.00"), "Compra 22/12", cuotas=1,
    )
    assert cuotas_22[0].fecha_vencimiento == vd

    # 2. Compra del 20/12 en 3 cuotas (cuota 1 pasa a 04/01; cuotas 2 y 3 no cambian)
    _, _, cuotas_20 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 20), Decimal("30000.00"), "Compra 20/12", cuotas=3,
    )
    c2_20_antes = cuotas_20[1].fecha_vencimiento
    c3_20_antes = cuotas_20[2].fecha_vencimiento

    # 3. Compra del 23/11 en 3 cuotas (cuota 2 vencía en VD -> pasa a 04/01)
    _, _, cuotas_23 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 11, 23), Decimal("9000.00"), "Compra 23/11", cuotas=3,
    )
    assert cuotas_23[1].fecha_vencimiento == vd
    c3_23_antes = cuotas_23[2].fecha_vencimiento

    res = tarjeta_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=usuario.id,
        tarjeta_id=tarjeta.id,
        vencimiento_actual=vd,
        fecha_cierre=date(2026, 12, 21),
        fecha_vencimiento=nuevo_venc,
        hoy=HOY_FIJO,
    )
    assert res["ok"] is True
    assert res["cuotas_movidas"] == 3

    for c in cuotas_22 + cuotas_20 + cuotas_23:
        db.refresh(c)
        db.refresh(c.transaccion)

    # Compra 22/12 en VE
    assert cuotas_22[0].fecha_vencimiento == ve
    assert cuotas_22[0].transaccion.fecha == ve

    # Compra 20/12: cuota 1 en 04/01, cuotas 2 y 3 iguales
    assert cuotas_20[0].fecha_vencimiento == nuevo_venc
    assert cuotas_20[0].transaccion.fecha == nuevo_venc
    assert cuotas_20[1].fecha_vencimiento == c2_20_antes
    assert cuotas_20[2].fecha_vencimiento == c3_20_antes

    # Compra 23/11: cuota 2 en 04/01, cuota 3 igual
    assert cuotas_23[1].fecha_vencimiento == nuevo_venc
    assert cuotas_23[1].transaccion.fecha == nuevo_venc
    assert cuotas_23[2].fecha_vencimiento == c3_23_antes


def test_fr2_cierre_mas_tarde_trae_compra_en_cuotas(db: Session, entorno):
    """FR.2: mover cierre al 28/12 trae compra en 3 cuotas del 26/12 a VD, VE y VF."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vd = fechas["dic"]
    _, ve = fechas["ene"]
    _, vf = fechas["feb"]

    _, _, cuotas_26 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 26), Decimal("60000.00"), "Compra 26/12", cuotas=3,
    )
    assert cuotas_26[0].fecha_vencimiento == ve

    res = tarjeta_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=usuario.id,
        tarjeta_id=tarjeta.id,
        vencimiento_actual=vd,
        fecha_cierre=date(2026, 12, 28),
        fecha_vencimiento=vd,
        hoy=HOY_FIJO,
    )
    assert res["cuotas_movidas"] == 3

    for c in cuotas_26:
        db.refresh(c)
        db.refresh(c.transaccion)

    assert [c.fecha_vencimiento for c in cuotas_26] == [vd, ve, vf]
    assert [c.transaccion.fecha for c in cuotas_26] == [vd, ve, vf]


def test_fr3_compra_proximo_resumen_a_proposito_no_se_toca(db: Session, entorno):
    """FR.3: compra del 26/12 enviada a propósito a próximo resumen (VF) no se toca."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vd = fechas["dic"]
    _, vf = fechas["feb"]

    _, _, cuotas_26 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 26), Decimal("12000.00"), "Compra diferida",
        cuotas=2, proximo_resumen=True,
    )
    assert cuotas_26[0].fecha_vencimiento == vf
    fechas_antes = [c.fecha_vencimiento for c in cuotas_26]

    res = tarjeta_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=usuario.id,
        tarjeta_id=tarjeta.id,
        vencimiento_actual=vd,
        fecha_cierre=date(2026, 12, 28),
        fecha_vencimiento=vd,
        hoy=HOY_FIJO,
    )
    assert res["cuotas_movidas"] == 0

    for c in cuotas_26:
        db.refresh(c)
    assert [c.fecha_vencimiento for c in cuotas_26] == fechas_antes


def test_fr4_grupo_cargado_desde_cuota_2_no_cambia_de_resumen(db: Session, entorno):
    """FR.4: grupo cargado desde cuota 2 con padre 22/12 no cambia de resumen con FR.1."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vn = fechas["nov"]
    _, vd = fechas["dic"]
    _, ve = fechas["ene"]
    nuevo_venc = date(2027, 1, 4)

    _, _, cuotas_g2 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 22), Decimal("30000.00"), "Cargado desde cuota 2",
        cuotas=3, cuota_inicial=2,
    )
    # Cuota 1 (pagada, nov), Cuota 2 (impaga, dic VD), Cuota 3 (impaga, ene VE)
    assert cuotas_g2[0].pagada is True
    assert cuotas_g2[0].fecha_vencimiento == vn
    assert cuotas_g2[1].pagada is False
    assert cuotas_g2[1].fecha_vencimiento == vd
    assert cuotas_g2[2].fecha_vencimiento == ve

    tarjeta_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=usuario.id,
        tarjeta_id=tarjeta.id,
        vencimiento_actual=vd,
        fecha_cierre=date(2026, 12, 21),
        fecha_vencimiento=nuevo_venc,
        hoy=HOY_FIJO,
    )

    for c in cuotas_g2:
        db.refresh(c)

    # El paso b no tocó el grupo: cuota 1 sigue en VN, cuota 2 sigue en dic (04/01),
    # cuota 3 sigue en VE (no fue desplazada a VF/VM).
    assert cuotas_g2[0].fecha_vencimiento == vn
    assert cuotas_g2[1].fecha_vencimiento == nuevo_venc
    assert cuotas_g2[2].fecha_vencimiento == ve


def test_fr5_cuota_pagada_no_se_toca(db: Session, entorno):
    """FR.5: una cuota pagada (pagada=True) del 22/12 nunca se mueve."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vd = fechas["dic"]

    _, _, cuotas_22 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 22), Decimal("5000.00"), "Compra ya pagada", cuotas=1,
    )
    cuotas_22[0].pagada = True
    db.commit()

    res = tarjeta_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=usuario.id,
        tarjeta_id=tarjeta.id,
        vencimiento_actual=vd,
        fecha_cierre=date(2026, 12, 21),
        fecha_vencimiento=date(2027, 1, 4),
        hoy=HOY_FIJO,
    )
    assert res["cuotas_movidas"] == 0
    db.refresh(cuotas_22[0])
    db.refresh(cuotas_22[0].transaccion)
    assert cuotas_22[0].fecha_vencimiento == vd
    assert cuotas_22[0].transaccion.fecha == vd


def test_fr6_409_resumen_pagado_o_vencido(db: Session, entorno):
    """FR.6: 409 con texto exacto si hay pago registrado o si ya venció."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vn = fechas["nov"]
    _, vd = fechas["dic"]
    esperado = "Solo se pueden cambiar las fechas de un resumen que todavía no pagaste."

    # (b) Vencimiento anterior a hoy (noviembre venció antes del 10/12)
    assert vn < HOY_FIJO
    with pytest.raises(HTTPException) as exc_venc:
        tarjeta_service.actualizar_fechas_resumen(
            db=db,
            usuario_id=usuario.id,
            tarjeta_id=tarjeta.id,
            vencimiento_actual=vn,
            fecha_cierre=date(2026, 11, 20),
            fecha_vencimiento=date(2026, 12, 4),
            hoy=HOY_FIJO,
        )
    assert exc_venc.value.status_code == 409
    assert exc_venc.value.detail == esperado

    # (a) Resumen futuro con pago registrado
    pago = Transaccion(
        id=uuid4(),
        usuario_id=usuario.id,
        billetera_id=billetera.id,
        tarjeta_id=tarjeta.id,
        categoria_id=categoria.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("10000.00"),
        moneda=Moneda.ARS,
        fecha=HOY_FIJO,
        metodo_pago=MetodoPago.DEBITO,
        origen=OrigenTransaccion.MANUAL,
        pago_resumen_vencimiento=vd,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        descripcion="Pago resumen dic",
    )
    db.add(pago)
    db.commit()

    with pytest.raises(HTTPException) as exc_pag:
        tarjeta_service.actualizar_fechas_resumen(
            db=db,
            usuario_id=usuario.id,
            tarjeta_id=tarjeta.id,
            vencimiento_actual=vd,
            fecha_cierre=date(2026, 12, 21),
            fecha_vencimiento=date(2027, 1, 4),
            hoy=HOY_FIJO,
        )
    assert exc_pag.value.status_code == 409
    assert exc_pag.value.detail == esperado


def test_fr7_400_mes_vencimiento_y_solape(db: Session, entorno):
    """FR.7: 400 con textos exactos para otro mes, vencimiento inválido y solape."""
    usuario, _, _, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vd = fechas["dic"]

    # (a) Cierre 30/11/2026 para el resumen de diciembre
    with pytest.raises(HTTPException) as exc_mes:
        tarjeta_service.actualizar_fechas_resumen(
            db=db,
            usuario_id=usuario.id,
            tarjeta_id=tarjeta.id,
            vencimiento_actual=vd,
            fecha_cierre=date(2026, 11, 30),
            fecha_vencimiento=date(2026, 12, 15),
            hoy=HOY_FIJO,
        )
    assert exc_mes.value.status_code == 400
    assert exc_mes.value.detail == "El cierre nuevo tiene que quedar en el mismo mes."

    # (b) Vencimiento 20/12/2026 con cierre 21/12/2026
    with pytest.raises(HTTPException) as exc_venc:
        tarjeta_service.actualizar_fechas_resumen(
            db=db,
            usuario_id=usuario.id,
            tarjeta_id=tarjeta.id,
            vencimiento_actual=vd,
            fecha_cierre=date(2026, 12, 21),
            fecha_vencimiento=date(2026, 12, 20),
            hoy=HOY_FIJO,
        )
    assert exc_venc.value.status_code == 400
    assert (
        exc_venc.value.detail
        == "El vencimiento tiene que ser posterior al cierre y dentro del mes siguiente."
    )

    # (c) Control 6 como función pura: cierre igual al anterior e igual al siguiente
    for cierre_invalido in (date(2026, 11, 24), date(2027, 1, 24)):
        with pytest.raises(HTTPException) as exc_solape:
            fechas_resumen_service.validar_cierre_sin_solape(
                fecha_cierre=cierre_invalido,
                cierre_anterior=date(2026, 11, 24),
                cierre_siguiente=date(2027, 1, 24),
            )
        assert exc_solape.value.status_code == 400
        assert exc_solape.value.detail == "Esas fechas se pisan con otro resumen."


def test_fr8_404_resumen_inexistente(db: Session, entorno):
    """FR.8: vencimiento_actual que no corresponde a ningún resumen -> 404."""
    usuario, _, _, tarjeta = entorno

    with pytest.raises(HTTPException) as exc_info:
        tarjeta_service.actualizar_fechas_resumen(
            db=db,
            usuario_id=usuario.id,
            tarjeta_id=tarjeta.id,
            vencimiento_actual=date(2026, 12, 18),
            fecha_cierre=date(2026, 12, 21),
            fecha_vencimiento=date(2027, 1, 4),
            hoy=HOY_FIJO,
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "No se encontró ese resumen."


def test_fr9_ruta_post_fechas_resumen(db: Session, entorno):
    """FR.9: POST /v1/tarjetas/{id}/fechas-resumen -> 200, 404 ajena y 422 sin campo."""
    usuario, _, _, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vd = fechas["dic"]

    otro = Usuario(
        id=uuid4(),
        nombre="Otro",
        apellido="Usuario",
        email=f"otro_{uuid4().hex[:8]}@test.com",
        estado=EstadoUsuario.ACTIVO,
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        moneda_principal=Moneda.ARS,
    )
    db.add(otro)
    db.commit()

    usuario_activo = {"actual": usuario}
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: usuario_activo["actual"]
    try:
        client = TestClient(app)

        # 200 con cuerpo completo
        r_ok = client.post(
            f"/tarjetas/{tarjeta.id}/fechas-resumen",
            json={
                "vencimiento_actual": vd.isoformat(),
                "fecha_cierre": "2026-12-21",
                "fecha_vencimiento": "2027-01-04",
            },
        )
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["ok"] is True
        assert body_ok["cuotas_movidas"] == 0

        # 422 sin vencimiento_actual
        r_422 = client.post(
            f"/tarjetas/{tarjeta.id}/fechas-resumen",
            json={
                "fecha_cierre": "2026-12-22",
                "fecha_vencimiento": "2027-01-05",
            },
        )
        assert r_422.status_code == 422

        # 404 con tarjeta de otro usuario
        usuario_activo["actual"] = otro
        r_404 = client.post(
            f"/tarjetas/{tarjeta.id}/fechas-resumen",
            json={
                "vencimiento_actual": "2027-01-04",
                "fecha_cierre": "2026-12-22",
                "fecha_vencimiento": "2027-01-05",
            },
        )
        assert r_404.status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_fr10_endpoint_resumen_refleja_cambio_de_fr1(db: Session, entorno):
    """FR.10: GET /v1/tarjetas/{id}/resumen muestra cierre 21/12 y compra 22/12 en enero."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, vd = fechas["dic"]

    _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 22), Decimal("15000.00"), "Compra 22/12", cuotas=1,
    )
    _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2026, 12, 20), Decimal("10000.00"), "Compra 20/12", cuotas=1,
    )

    tarjeta_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=usuario.id,
        tarjeta_id=tarjeta.id,
        vencimiento_actual=vd,
        fecha_cierre=date(2026, 12, 21),
        fecha_vencimiento=date(2027, 1, 4),
        hoy=HOY_FIJO,
    )

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: usuario
    try:
        client = TestClient(app)
        resp = client.get(f"/tarjetas/{tarjeta.id}/resumen")
        assert resp.status_code == 200
        data = resp.json()
        assert data["fecha_cierre_proximo"] == "2026-12-21"
        assert data["fecha_vencimiento_proximo"] == "2027-01-04"

        desc_actual = [c["descripcion"] for c in data["cuotas_resumen_actual"]]
        desc_siguiente = [c["descripcion"] for c in data["cuotas_resumen_siguiente"]]
        assert any("Compra 20/12" in d for d in desc_actual)
        assert not any("Compra 22/12" in d for d in desc_actual)
        assert any("Compra 22/12" in d for d in desc_siguiente)
    finally:
        app.dependency_overrides.clear()


def test_fr11_rollback_atomico_si_falla_a_mitad(db: Session, entorno, monkeypatch):
    """FR.11: si falla después de guardar la fila, no queda fila ni cuotas movidas."""
    usuario, billetera, categoria, tarjeta = entorno
    fechas = _fechas_calendario(tarjeta)
    _, ve = fechas["ene"]

    # Enero 2027 no tiene fila previa en fechas_resumen_tarjeta
    antes_ene = (
        db.query(FechaResumenTarjeta)
        .filter(
            FechaResumenTarjeta.tarjeta_id == tarjeta.id,
            FechaResumenTarjeta.fecha_cierre >= date(2027, 1, 1),
            FechaResumenTarjeta.fecha_cierre <= date(2027, 1, 31),
        )
        .all()
    )
    assert antes_ene == []

    _, _, cuotas_22 = _crear_compra_tarjeta(
        db, usuario.id, billetera.id, categoria.id, tarjeta.id,
        date(2027, 1, 22), Decimal("8000.00"), "Compra 22/01", cuotas=1,
    )
    assert cuotas_22[0].fecha_vencimiento == ve

    def _fallar_despues_del_flush(**_kwargs):
        raise RuntimeError("fallo forzado en mitad de transacción")

    monkeypatch.setattr(
        fechas_resumen_service,
        "_mover_cuotas_por_cambio_fechas",
        _fallar_despues_del_flush,
    )

    with pytest.raises(RuntimeError, match="fallo forzado"):
        tarjeta_service.actualizar_fechas_resumen(
            db=db,
            usuario_id=usuario.id,
            tarjeta_id=tarjeta.id,
            vencimiento_actual=ve,
            fecha_cierre=date(2027, 1, 21),
            fecha_vencimiento=date(2027, 2, 4),
            hoy=HOY_FIJO,
        )

    despues_ene = (
        db.query(FechaResumenTarjeta)
        .filter(
            FechaResumenTarjeta.tarjeta_id == tarjeta.id,
            FechaResumenTarjeta.fecha_cierre >= date(2027, 1, 1),
            FechaResumenTarjeta.fecha_cierre <= date(2027, 1, 31),
        )
        .all()
    )
    assert despues_ene == []
    db.refresh(cuotas_22[0])
    db.refresh(cuotas_22[0].transaccion)
    assert cuotas_22[0].fecha_vencimiento == ve
    assert cuotas_22[0].transaccion.fecha == ve


def test_fr12_details_backend_cumplen_reglas_texto_web():
    """FR.12: todos los textos detail de Parte T pasan problemas_texto_web."""
    details = [
        fechas_resumen_service.ERR_TARJETA_NO_ENCONTRADA,
        fechas_resumen_service.ERR_RESUMEN_NO_ENCONTRADO,
        fechas_resumen_service.ERR_RESUMEN_PAGADO_O_VENCIDO,
        fechas_resumen_service.ERR_VENCIMIENTO_CIERRE,
        fechas_resumen_service.ERR_CIERRE_OTRO_MES,
        fechas_resumen_service.ERR_FECHAS_SE_PISAN,
    ]
    for texto in details:
        assert problemas_texto_web(texto) == [], f"Texto inválido: {texto!r}"
