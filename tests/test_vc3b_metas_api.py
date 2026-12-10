"""Pruebas de API de metas con cuentas, avance, edición, consejos y exportación (V3b)."""
from __future__ import annotations

import csv
from datetime import datetime, time, timedelta
from decimal import Decimal
import io
import sqlite3
import uuid
import zipfile

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app as fastapi_app
from app.models.billetera import (
    Billetera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.movimiento_meta import TipoMovimientoMeta
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.schemas.meta import MetaCreate, MetaRead
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.services import (
    consejos_extra_datos,
    dashboard_service,
    dolar_service,
    exportacion_datos_service,
    gasto_filas,
    meta_service,
    metas_cuentas_service,
    saldo_billetera_service,
)
from app.utils.fecha import TZ_ARGENTINA, hoy_argentina


def _dec(valor) -> Decimal:
    """Convierte un monto numérico del JSON a Decimal con 2 decimales."""
    return Decimal(str(valor)).quantize(Decimal("0.01"))


def _mensaje_error(resp) -> str:
    """Extrae el texto de error del formato estándar de la API."""
    data = resp.json()
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return str(data["error"]["message"])
    if isinstance(data, dict) and "detail" in data:
        return str(data["detail"])
    return str(data)


@pytest.fixture(autouse=True)
def _prohibir_red_dolar(monkeypatch):
    """Impide llamadas a internet o a la cotización de referencia salvo parche explícito."""

    def _prohibido_dolar(*_args, **_kwargs):
        raise AssertionError("No debía consultarse la cotización del dólar.")

    monkeypatch.setattr(
        meta_service, "_obtener_cotizacion_referencia_meta", _prohibido_dolar
    )
    monkeypatch.setattr(
        dolar_service, "get_cotizaciones_dolar", _prohibido_dolar
    )


@pytest.fixture
def db_sqlite(monkeypatch):
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_proc = sa_types.Uuid.bind_processor

    def _safe_uuid_proc(self, dialect):
        proc = orig_uuid_proc(self, dialect)
        if proc is None:
            return None

        def process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return process

    monkeypatch.setattr(sa_types.Uuid, "bind_processor", _safe_uuid_proc)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = session_local()
    try:
        yield session
    finally:
        fastapi_app.dependency_overrides.clear()
        session.close()
        engine.dispose()
        if not had_sqlite:
            specs = getattr(
                getattr(JSONB, "_compiler_dispatcher", None), "specs", None
            )
            if isinstance(specs, dict):
                specs.pop("sqlite", None)


def _crear_usuario(db: Session, sufijo: str) -> Usuario:
    """Crea un usuario activo en la sesión de prueba."""
    u = Usuario(
        id=uuid.uuid4(),
        email=f"vc3b_meta_{sufijo}_{uuid.uuid4().hex[:6]}@test.com",
        nombre=f"Usuario {sufijo}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        is_admin=False,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _cliente_con_usuario(db: Session, user: Usuario) -> TestClient:
    """Construye TestClient con dependencias de BD y usuario sobreescritas."""

    def _override_db():
        yield db

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(fastapi_app)


def _armar_p1(db: Session) -> tuple[Usuario, dict[str, Billetera]]:
    """Crea persona P1 con Galicia, Galicia USD, Reserva, Alquiler, IOL y Plazo fijo."""
    u = _crear_usuario(db, "p1")
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(10, 0), tzinfo=TZ_ARGENTINA)

    efectivo = Billetera(
        usuario_id=u.id,
        nombre="Efectivo Pesos",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("10000.00"),
        saldo_actual=Decimal("10000.00"),
        es_efectivo=True,
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0,
    )
    db.add(efectivo)
    db.flush()

    galicia = Billetera(
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0 + timedelta(minutes=1),
    )
    db.add(galicia)
    db.flush()

    galicia_usd = Billetera(
        usuario_id=u.id,
        nombre="Galicia USD",
        moneda=Moneda.USD,
        saldo_inicial=Decimal("50.00"),
        saldo_actual=Decimal("50.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0 + timedelta(minutes=2),
    )
    db.add(galicia_usd)
    db.flush()

    reserva = Billetera(
        usuario_id=u.id,
        nombre="Reserva",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("30000.00"),
        saldo_actual=Decimal("30000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0 + timedelta(minutes=3),
    )
    db.add(reserva)
    db.flush()

    alquiler = Billetera(
        usuario_id=u.id,
        nombre="Alquiler",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("20000.00"),
        saldo_actual=Decimal("20000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.GASTOS_MES,
        fecha_creacion=t0 + timedelta(minutes=4),
    )
    db.add(alquiler)
    db.flush()

    iol = Billetera(
        usuario_id=u.id,
        nombre="IOL",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("200000.00"),
        saldo_actual=Decimal("200000.00"),
        entidad_id="iol",
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        fecha_creacion=t0 + timedelta(minutes=5),
    )
    db.add(iol)
    db.flush()

    plazo_fijo = Billetera(
        usuario_id=u.id,
        nombre="Plazo fijo",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        entidad_id="galicia",
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        tna=Decimal("30.00"),
        pf_monto=Decimal("100000.00"),
        pf_fecha_constitucion=hoy - timedelta(days=10),
        pf_fecha_vencimiento=hoy + timedelta(days=20),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
        fecha_creacion=t0 + timedelta(minutes=6),
    )
    db.add(plazo_fijo)
    db.commit()

    cuentas = {
        "efectivo": efectivo,
        "galicia": galicia,
        "galicia_usd": galicia_usd,
        "reserva": reserva,
        "alquiler": alquiler,
        "iol": iol,
        "plazo_fijo": plazo_fijo,
    }
    for b in cuentas.values():
        db.refresh(b)
    return u, cuentas


def _crear_viaje(db: Session, usuario_id: uuid.UUID) -> Meta:
    """Crea meta Viaje ARS objetivo 500.000 sin movimientos."""
    return meta_service.crear_meta(
        db,
        usuario_id,
        MetaCreate(
            nombre="Viaje",
            monto_objetivo=Decimal("500000.00"),
            moneda=Moneda.ARS,
        ),
    )


def _crear_auto(
    db: Session,
    usuario_id: uuid.UUID,
    galicia: Billetera,
) -> Meta:
    """Crea meta Auto ARS objetivo 100.000 con un aporte de 40.000 desde Galicia."""
    auto = meta_service.crear_meta(
        db,
        usuario_id,
        MetaCreate(
            nombre="Auto",
            monto_objetivo=Decimal("100000.00"),
            moneda=Moneda.ARS,
        ),
    )
    meta_service.registrar_movimiento(
        db,
        usuario_id,
        auto.id,
        MovimientoMetaCreate(
            tipo=TipoMovimientoMeta.APORTE,
            monto=Decimal("40000.00"),
            moneda_movimiento=Moneda.ARS,
            billetera_id=galicia.id,
            fecha=hoy_argentina(),
        ),
    )
    db.refresh(auto)
    db.refresh(galicia)
    return auto


def _crear_fondo_auto(db: Session, usuario_id: uuid.UUID) -> Billetera:
    """Crea apartado de ahorro Fondo auto ARS 25.000 en Galicia."""
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(10, 30), tzinfo=TZ_ARGENTINA)
    fondo = Billetera(
        usuario_id=usuario_id,
        nombre="Fondo auto",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("25000.00"),
        saldo_actual=Decimal("25000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0,
    )
    db.add(fondo)
    db.commit()
    db.refresh(fondo)
    return fondo


def _armar_p2(db: Session) -> tuple[Usuario, Billetera, Meta]:
    """Crea persona P2 con una cuenta Ajena ARS y una meta Ajena ARS."""
    p2 = _crear_usuario(db, "p2")
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(11, 0), tzinfo=TZ_ARGENTINA)
    ajena = Billetera(
        usuario_id=p2.id,
        nombre="Ajena",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("50000.00"),
        saldo_actual=Decimal("50000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0,
    )
    db.add(ajena)
    db.commit()
    db.refresh(ajena)
    meta_ajena = meta_service.crear_meta(
        db,
        p2.id,
        MetaCreate(
            nombre="Ajena",
            monto_objetivo=Decimal("50000.00"),
            moneda=Moneda.ARS,
        ),
    )
    return p2, ajena, meta_ajena


def _contar_metas_cuentas(db: Session) -> int:
    """Cuenta la cantidad total de vínculos en metas_cuentas."""
    return int(db.execute(select(func.count(MetaCuenta.id))).scalar_one())


# ==============================================================================
# PARTE A — LA API DEVUELVE EL AVANCE
# ==============================================================================


def test_mr1_avance_y_cuentas_en_meta_read(db_sqlite: Session):
    """MR.1: unir Reserva a Viaje devuelve avance, aportado_fuera, cuentas y restante."""
    p1, ctas = _armar_p1(db_sqlite)
    viaje = _crear_viaje(db_sqlite, p1.id)
    reserva = ctas["reserva"]
    client = _cliente_con_usuario(db_sqlite, p1)

    resp = client.post(
        f"/goals/{viaje.id}/cuentas",
        json={"billetera_id": str(reserva.id)},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    def _verificar_viaje(data: dict) -> None:
        assert _dec(data["avance"]) == Decimal("30000.00")
        assert _dec(data["aportado_fuera"]) == Decimal("0.00")
        assert _dec(data["monto_actual"]) == Decimal("0.00")
        assert _dec(data["restante"]) == Decimal("470000.00")
        assert _dec(data["excedente"]) == Decimal("0.00")
        assert data["estado"] == "activa"
        assert data["pregunta_aportes_viejos"] is False
        assert len(data["cuentas"]) == 1
        cta = data["cuentas"][0]
        assert cta["billetera_id"] == str(reserva.id)
        assert cta["nombre_visible"] == "Galicia · Reserva"
        assert cta["moneda"] == "ARS"
        assert _dec(cta["saldo_actual"]) == Decimal("30000.00")
        assert cta["tipo_cuenta"] == "apartado"
        assert cta["es_plazo_fijo"] is False

    _verificar_viaje(body)

    resp_get = client.get(f"/goals/{viaje.id}")
    assert resp_get.status_code == 200, resp_get.text
    _verificar_viaje(resp_get.json())

    resp_list = client.get("/goals")
    assert resp_list.status_code == 200, resp_list.text
    filas = [m for m in resp_list.json() if m["id"] == str(viaje.id)]
    assert len(filas) == 1
    _verificar_viaje(filas[0])


def test_mr2_meta_sin_cuentas_compatible(db_sqlite: Session):
    """MR.2: meta sin cuentas devuelve avance igual a monto_actual y pregunta True."""
    p1, ctas = _armar_p1(db_sqlite)
    auto = _crear_auto(db_sqlite, p1.id, ctas["galicia"])
    client = _cliente_con_usuario(db_sqlite, p1)

    resp = client.get(f"/goals/{auto.id}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert _dec(data["avance"]) == Decimal("40000.00")
    assert _dec(data["aportado_fuera"]) == Decimal("40000.00")
    assert _dec(data["monto_actual"]) == Decimal("40000.00")
    assert data["cuentas"] == []
    assert _dec(data["restante"]) == Decimal("60000.00")
    assert data["pregunta_aportes_viejos"] is True

    resp_list = client.get("/goals")
    assert resp_list.status_code == 200, resp_list.text
    fila = [m for m in resp_list.json() if m["id"] == str(auto.id)][0]
    referencia = MetaRead.model_validate(auto)
    assert _dec(fila["restante"]) == referencia.restante
    assert _dec(fila["excedente"]) == referencia.excedente


def test_mr3_meta_otra_moneda_con_y_sin_dolar(db_sqlite: Session, monkeypatch):
    """MR.3: meta USD con cuenta ARS convierte con dólar y sin dólar devuelve null."""
    p1, ctas = _armar_p1(db_sqlite)
    dolares = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(
            nombre="Dólares",
            monto_objetivo=Decimal("1000.00"),
            moneda=Moneda.USD,
        ),
    )
    monkeypatch.setattr(
        meta_service,
        "_obtener_cotizacion_referencia_meta",
        lambda _db, _tipo="blue": Decimal("1000.00"),
    )
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, dolares.id, ctas["iol"].id, None
    )

    client = _cliente_con_usuario(db_sqlite, p1)
    resp = client.get(f"/goals/{dolares.id}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert _dec(data["avance"]) == Decimal("200.00")
    assert _dec(data["restante"]) == Decimal("800.00")
    assert len(data["cuentas"]) == 1
    assert data["cuentas"][0]["moneda"] == "ARS"
    assert _dec(data["cuentas"][0]["saldo_actual"]) == Decimal("200000.00")

    monkeypatch.setattr(
        meta_service,
        "_obtener_cotizacion_referencia_meta",
        lambda _db, _tipo="blue": None,
    )
    resp_sin = client.get(f"/goals/{dolares.id}")
    assert resp_sin.status_code == 200, resp_sin.text
    data_sin = resp_sin.json()
    assert data_sin["avance"] is None
    assert _dec(data_sin["restante"]) == Decimal("1000.00")
    assert data_sin["estado"] == "activa"


def test_tm1_totales_metas_suman_avance(db_sqlite: Session):
    """TM.1: GET /goals/totales suma el avance de metas respaldadas y sin cuentas."""
    p1, ctas = _armar_p1(db_sqlite)
    viaje = _crear_viaje(db_sqlite, p1.id)
    _crear_auto(db_sqlite, p1.id, ctas["galicia"])
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, viaje.id, ctas["reserva"].id, None
    )

    client = _cliente_con_usuario(db_sqlite, p1)
    resp = client.get("/goals/totales")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert _dec(data["ARS"]["objetivo"]) == Decimal("600000.00")
    assert _dec(data["ARS"]["ahorrado"]) == Decimal("70000.00")


def test_es1_estado_por_saldo_al_leer_y_pausada(db_sqlite: Session):
    """ES.1: el estado se sincroniza al leer por API y respeta el estado pausada."""
    p1, ctas = _armar_p1(db_sqlite)
    reserva = ctas["reserva"]
    hoy = hoy_argentina()
    chica = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(
            nombre="Chica",
            monto_objetivo=Decimal("32000.00"),
            moneda=Moneda.ARS,
        ),
    )
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, chica.id, reserva.id, None
    )
    db_sqlite.refresh(chica)
    assert chica.estado == EstadoMeta.ACTIVA

    saldo_billetera_service.aplicar_impacto_saldo(
        reserva, Decimal("5000.00"), hoy
    )
    db_sqlite.commit()
    db_sqlite.refresh(chica)
    assert chica.estado == EstadoMeta.ACTIVA

    client = _cliente_con_usuario(db_sqlite, p1)
    resp_get = client.get(f"/goals/{chica.id}")
    assert resp_get.status_code == 200, resp_get.text
    assert resp_get.json()["estado"] == "completada"
    db_sqlite.refresh(chica)
    assert chica.estado == EstadoMeta.COMPLETADA

    resp_tot = client.get("/goals/totales")
    assert resp_tot.status_code == 200, resp_tot.text
    assert resp_tot.json() == {}

    saldo_billetera_service.aplicar_impacto_saldo(
        reserva, Decimal("-10000.00"), hoy
    )
    db_sqlite.commit()
    resp_list = client.get("/goals")
    assert resp_list.status_code == 200, resp_list.text
    fila = [m for m in resp_list.json() if m["id"] == str(chica.id)][0]
    assert fila["estado"] == "activa"
    db_sqlite.refresh(chica)
    assert chica.estado == EstadoMeta.ACTIVA

    resp_patch = client.patch(
        f"/goals/{chica.id}", json={"estado": "pausada"}
    )
    assert resp_patch.status_code == 200, resp_patch.text
    assert resp_patch.json()["estado"] == "pausada"

    saldo_billetera_service.aplicar_impacto_saldo(
        reserva, Decimal("20000.00"), hoy
    )
    db_sqlite.commit()
    resp_pausada = client.get(f"/goals/{chica.id}")
    assert resp_pausada.status_code == 200, resp_pausada.text
    assert resp_pausada.json()["estado"] == "pausada"


def test_es2_sincronizar_estado_no_toca_meta_sin_cuentas(db_sqlite: Session):
    """ES.2: sin cuentas ni aportes_en_cuentas, sincronizar_estado no cambia nada."""
    p1, ctas = _armar_p1(db_sqlite)
    auto = _crear_auto(db_sqlite, p1.id, ctas["galicia"])
    auto.monto_objetivo = Decimal("30000.00")

    cambio = metas_cuentas_service.sincronizar_estado(db_sqlite, auto)
    assert cambio is False
    assert auto.estado == EstadoMeta.ACTIVA


# ==============================================================================
# PARTE B — UNIR Y SEPARAR
# ==============================================================================


def test_cu1_cuentas_para_unir_filtro_orden_y_404(db_sqlite: Session):
    """CU.1: cuentas-para-unir filtra por tipo/disponibilidad, respeta orden y da 404 ajeno."""
    p1, ctas = _armar_p1(db_sqlite)
    _p2, _ajena, meta_ajena = _armar_p2(db_sqlite)
    viaje = _crear_viaje(db_sqlite, p1.id)
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, viaje.id, ctas["reserva"].id, None
    )

    client = _cliente_con_usuario(db_sqlite, p1)
    resp = client.get(f"/goals/{viaje.id}/cuentas-para-unir")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["pregunta_aportes_viejos"] is False
    assert _dec(data["aportado_fuera"]) == Decimal("0.00")

    ids = [c["billetera_id"] for c in data["cuentas"]]
    # D-AP (09/12/2026): cualquier apartado se puede unir, también el de gastos (Alquiler)
    esperados = {
        str(ctas["alquiler"].id), str(ctas["iol"].id), str(ctas["plazo_fijo"].id)
    }
    assert set(ids) == esperados
    assert len(ids) == 3

    pf_item = [
        c for c in data["cuentas"] if c["billetera_id"] == str(ctas["plazo_fijo"].id)
    ][0]
    assert pf_item["es_plazo_fijo"] is True
    assert pf_item["nombre_visible"] == "Galicia · Plazo fijo"

    # Orden igual al de GET /contenedores
    resp_cont = client.get("/contenedores")
    assert resp_cont.status_code == 200, resp_cont.text
    orden_cont = [
        cta["id"]
        for cont in resp_cont.json()
        for cta in cont["cuentas"]
        if cta["id"] in esperados
    ]
    assert ids == orden_cont

    # Meta ajena -> 404
    resp_404 = client.get(f"/goals/{meta_ajena.id}/cuentas-para-unir")
    assert resp_404.status_code == 404
    assert _mensaje_error(resp_404) == "No se encontró esa meta."

    # Escenario P1 + Auto (sin Viaje): pregunta_aportes_viejos True y 4 cuentas
    p1_b, ctas_b = _armar_p1(db_sqlite)
    auto = _crear_auto(db_sqlite, p1_b.id, ctas_b["galicia"])
    client_b = _cliente_con_usuario(db_sqlite, p1_b)
    resp_auto = client_b.get(f"/goals/{auto.id}/cuentas-para-unir")
    assert resp_auto.status_code == 200, resp_auto.text
    data_auto = resp_auto.json()
    assert data_auto["pregunta_aportes_viejos"] is True
    assert _dec(data_auto["aportado_fuera"]) == Decimal("40000.00")
    ids_auto = {c["billetera_id"] for c in data_auto["cuentas"]}
    assert ids_auto == {
        str(ctas_b["reserva"].id),
        str(ctas_b["alquiler"].id),
        str(ctas_b["iol"].id),
        str(ctas_b["plazo_fijo"].id),
    }


def test_un1_unir_cuenta_y_validaciones(db_sqlite: Session):
    """UN.1: unir cuenta con aportes previos, pregunta obligatoria y todos los 400/404."""
    p1, ctas = _armar_p1(db_sqlite)
    _p2, ajena, meta_ajena = _armar_p2(db_sqlite)
    auto = _crear_auto(db_sqlite, p1.id, ctas["galicia"])
    fondo_auto = _crear_fondo_auto(db_sqlite, p1.id)
    client = _cliente_con_usuario(db_sqlite, p1)

    # Sin plata_ya_en_cuenta -> 400 y sin guardar nada
    antes_mc = _contar_metas_cuentas(db_sqlite)
    antes_aec = Decimal(str(auto.aportes_en_cuentas))
    resp_falta = client.post(
        f"/goals/{auto.id}/cuentas",
        json={"billetera_id": str(fondo_auto.id)},
    )
    assert resp_falta.status_code == 400
    assert (
        _mensaje_error(resp_falta)
        == "Falta saber si lo que ya aportaste está en esa cuenta."
    )
    assert _contar_metas_cuentas(db_sqlite) == antes_mc
    db_sqlite.refresh(auto)
    assert Decimal(str(auto.aportes_en_cuentas)) == antes_aec

    # Con plata_ya_en_cuenta: true -> 200
    resp_ok = client.post(
        f"/goals/{auto.id}/cuentas",
        json={
            "billetera_id": str(fondo_auto.id),
            "plata_ya_en_cuenta": True,
        },
    )
    assert resp_ok.status_code == 200, resp_ok.text
    body = resp_ok.json()
    assert _dec(body["avance"]) == Decimal("40000.00")
    assert _dec(body["aportado_fuera"]) == Decimal("15000.00")
    assert body["pregunta_aportes_viejos"] is False
    db_sqlite.refresh(auto)
    assert _dec(auto.aportes_en_cuentas) == Decimal("25000.00")

    # Validaciones con Viaje creada y unida a Reserva
    viaje = _crear_viaje(db_sqlite, p1.id)
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, viaje.id, ctas["reserva"].id, None
    )

    casos_error = [
        (
            auto.id,
            ctas["reserva"].id,
            400,
            "Esa cuenta ya es de la meta Viaje.",
        ),
        (
            auto.id,
            ctas["galicia"].id,
            400,
            "Solo se puede unir un apartado o una cuenta de inversión.",
        ),
        (
            auto.id,
            fondo_auto.id,
            400,
            "Esa cuenta ya está unida a esta meta.",
        ),
        (
            auto.id,
            ajena.id,
            404,
            "No se encontró esa cuenta.",
        ),
        (
            meta_ajena.id,
            ctas["iol"].id,
            404,
            "No se encontró esa meta.",
        ),
    ]
    for m_id, b_id, codigo, texto in casos_error:
        mc_pre = _contar_metas_cuentas(db_sqlite)
        db_sqlite.refresh(auto)
        aec_pre = Decimal(str(auto.aportes_en_cuentas))
        r = client.post(
            f"/goals/{m_id}/cuentas",
            json={"billetera_id": str(b_id), "plata_ya_en_cuenta": False},
        )
        assert r.status_code == codigo, f"{m_id}/{b_id}: {r.text}"
        assert _mensaje_error(r) == texto
        assert _contar_metas_cuentas(db_sqlite) == mc_pre
        db_sqlite.refresh(auto)
        assert Decimal(str(auto.aportes_en_cuentas)) == aec_pre


def test_sp1_separar_cuenta_y_404_repetido(db_sqlite: Session):
    """SP.1: separar cuenta conserva aportes_en_cuentas y saldo; repetir da 404."""
    p1, ctas = _armar_p1(db_sqlite)
    auto = _crear_auto(db_sqlite, p1.id, ctas["galicia"])
    fondo_auto = _crear_fondo_auto(db_sqlite, p1.id)
    client = _cliente_con_usuario(db_sqlite, p1)

    resp_unir = client.post(
        f"/goals/{auto.id}/cuentas",
        json={
            "billetera_id": str(fondo_auto.id),
            "plata_ya_en_cuenta": True,
        },
    )
    assert resp_unir.status_code == 200, resp_unir.text

    resp_sep = client.delete(f"/goals/{auto.id}/cuentas/{fondo_auto.id}")
    assert resp_sep.status_code == 200, resp_sep.text
    data = resp_sep.json()
    assert data["cuentas"] == []
    assert _dec(data["avance"]) == Decimal("15000.00")
    assert _dec(data["aportado_fuera"]) == Decimal("15000.00")
    assert _dec(data["restante"]) == Decimal("85000.00")

    db_sqlite.refresh(auto)
    db_sqlite.refresh(fondo_auto)
    assert _dec(auto.aportes_en_cuentas) == Decimal("25000.00")
    assert _dec(fondo_auto.saldo_actual) == Decimal("25000.00")

    mc_pre = _contar_metas_cuentas(db_sqlite)
    resp_404 = client.delete(f"/goals/{auto.id}/cuentas/{fondo_auto.id}")
    assert resp_404.status_code == 404
    assert _mensaje_error(resp_404) == "Esa cuenta no está unida a esta meta."
    assert _contar_metas_cuentas(db_sqlite) == mc_pre
    db_sqlite.refresh(auto)
    assert _dec(auto.aportes_en_cuentas) == Decimal("25000.00")


# ==============================================================================
# PARTE D — ELIMINAR, EDITAR, CONSEJOS Y EXPORTACIÓN
# ==============================================================================


def test_el1_eliminar_meta_con_cuentas_y_aportado_fuera(db_sqlite: Session):
    """EL.1: eliminar permite borrar si aportado_fuera es 0 y no toca saldos."""
    p1, ctas = _armar_p1(db_sqlite)
    reserva = ctas["reserva"]
    viaje = _crear_viaje(db_sqlite, p1.id)
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, viaje.id, reserva.id, None
    )
    client = _cliente_con_usuario(db_sqlite, p1)

    resp_del_viaje = client.delete(f"/goals/{viaje.id}")
    assert resp_del_viaje.status_code == 200, resp_del_viaje.text
    assert _contar_metas_cuentas(db_sqlite) == 0
    db_sqlite.refresh(reserva)
    assert _dec(reserva.saldo_actual) == Decimal("30000.00")

    auto = _crear_auto(db_sqlite, p1.id, ctas["galicia"])
    fondo_auto = _crear_fondo_auto(db_sqlite, p1.id)
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, auto.id, fondo_auto.id, True
    )

    resp_bloqueo = client.delete(f"/goals/{auto.id}")
    assert resp_bloqueo.status_code == 400
    assert (
        _mensaje_error(resp_bloqueo)
        == "La meta todavía tiene plata. Retirala antes de eliminarla."
    )

    meta_service.registrar_movimiento(
        db_sqlite,
        p1.id,
        auto.id,
        MovimientoMetaCreate(
            tipo=TipoMovimientoMeta.RETIRO,
            monto=Decimal("15000.00"),
            moneda_movimiento=Moneda.ARS,
            billetera_id=ctas["galicia"].id,
            fecha=hoy_argentina(),
        ),
    )
    db_sqlite.refresh(auto)
    assert _dec(auto.monto_actual) == Decimal("25000.00")
    assert _dec(auto.aportes_en_cuentas) == Decimal("25000.00")

    resp_del_auto = client.delete(f"/goals/{auto.id}")
    assert resp_del_auto.status_code == 200, resp_del_auto.text
    assert _contar_metas_cuentas(db_sqlite) == 0
    db_sqlite.refresh(fondo_auto)
    assert _dec(fondo_auto.saldo_actual) == Decimal("25000.00")


def test_ac1_editar_meta_usa_avance_y_bloquea_moneda_con_cuentas(
    db_sqlite: Session,
):
    """AC.1: editar meta recalcula estado por avance y bloquea cambio de moneda con cuentas."""
    p1, ctas = _armar_p1(db_sqlite)
    viaje = _crear_viaje(db_sqlite, p1.id)
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, viaje.id, ctas["reserva"].id, None
    )
    client = _cliente_con_usuario(db_sqlite, p1)

    r_comp = client.patch(
        f"/goals/{viaje.id}", json={"monto_objetivo": "30000.00"}
    )
    assert r_comp.status_code == 200, r_comp.text
    assert r_comp.json()["estado"] == "completada"
    assert _dec(r_comp.json()["avance"]) == Decimal("30000.00")

    r_act = client.patch(
        f"/goals/{viaje.id}", json={"monto_objetivo": "50000.00"}
    )
    assert r_act.status_code == 200, r_act.text
    assert r_act.json()["estado"] == "activa"

    r_est = client.patch(f"/goals/{viaje.id}", json={"estado": "completada"})
    assert r_est.status_code == 400
    assert (
        _mensaje_error(r_est)
        == "No se puede marcar como completada una meta que no ha alcanzado su objetivo."
    )

    r_mon = client.patch(f"/goals/{viaje.id}", json={"moneda": "USD"})
    assert r_mon.status_code == 400
    assert (
        _mensaje_error(r_mon)
        == "Separá las cuentas de la meta antes de cambiarle la moneda."
    )

    # Meta sin cuentas ni movimientos sí puede cambiar de moneda
    libre = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(
            nombre="Libre",
            monto_objetivo=Decimal("10000.00"),
            moneda=Moneda.ARS,
        ),
    )
    r_ok_mon = client.patch(f"/goals/{libre.id}", json={"moneda": "USD"})
    assert r_ok_mon.status_code == 200, r_ok_mon.text
    assert r_ok_mon.json()["moneda"] == "USD"


def test_co1_consejos_extra_usa_avance_sin_red(db_sqlite: Session):
    """CO.1: recolectar_extra carga MetaDato.actual con ahorrado_sin_red sin red."""
    p1, ctas = _armar_p1(db_sqlite)
    viaje = _crear_viaje(db_sqlite, p1.id)
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, viaje.id, ctas["reserva"].id, None
    )
    _crear_auto(db_sqlite, p1.id, ctas["galicia"])

    hoy = hoy_argentina()
    ciclo_actual = dashboard_service.get_ciclo_fechas(p1, hoy)
    cerrados = gasto_filas.ciclos_cerrados(
        p1, ciclo_actual[0], hoy - timedelta(days=120), hasta=3
    )

    datos = consejos_extra_datos.recolectar_extra(
        db_sqlite, p1, hoy, cerrados, ciclo_actual
    )
    por_nombre = {m.nombre: m for m in datos.metas}
    assert por_nombre["Viaje"].actual == Decimal("30000.00")
    assert por_nombre["Auto"].actual == Decimal("40000.00")


def test_ex1_exportacion_metas_csv_usa_avance(db_sqlite: Session):
    """EX.1: exportar_zip escribe el avance en la columna Ahorrado de metas.csv."""
    p1, ctas = _armar_p1(db_sqlite)
    viaje = _crear_viaje(db_sqlite, p1.id)
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, viaje.id, ctas["reserva"].id, None
    )
    _crear_auto(db_sqlite, p1.id, ctas["galicia"])

    hoy = hoy_argentina()
    raw_zip = exportacion_datos_service.exportar_zip(db_sqlite, p1.id, hoy)
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        contenido = zf.read("metas.csv").decode("utf-8-sig")

    filas = list(csv.DictReader(io.StringIO(contenido), delimiter=";"))
    por_nombre = {f["Nombre"]: f for f in filas}
    fmt = exportacion_datos_service.formatear_monto_csv
    assert por_nombre["Viaje"]["Ahorrado"] == fmt(Decimal("30000.00"))
    assert por_nombre["Auto"]["Ahorrado"] == fmt(Decimal("40000.00"))
