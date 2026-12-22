"""Pruebas de pases de meta, límites web y simulación con avance (V3b parte C y MW.3)."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
import sqlite3
import uuid

from dateutil.relativedelta import relativedelta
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
from app.models.movimiento_meta import MovimientoMeta, TipoMovimientoMeta
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.schemas.meta import MetaCreate
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.services import dolar_service, meta_service, metas_cuentas_service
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


def _snapshot(db: Session) -> tuple[int, int, int, dict[uuid.UUID, Decimal]]:
    """Toma foto de conteos y saldos de todas las cuentas en la BD."""
    n_tr = db.execute(select(func.count(TransferenciaInterna.id))).scalar_one()
    n_tx = db.execute(select(func.count(Transaccion.id))).scalar_one()
    n_mm = db.execute(select(func.count(MovimientoMeta.id))).scalar_one()
    filas = db.execute(select(Billetera.id, Billetera.saldo_actual)).all()
    saldos = {bid: Decimal(str(saldo)) for bid, saldo in filas}
    return int(n_tr), int(n_tx), int(n_mm), saldos


@pytest.fixture(autouse=True)
def _prohibir_red_dolar(monkeypatch):
    """Impide llamadas a internet o a la cotización de referencia."""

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
        email=f"vc3b_sim_{sufijo}_{uuid.uuid4().hex[:6]}@test.com",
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


def _armar_viaje_con_reserva(
    db: Session,
) -> tuple[Usuario, Billetera, Meta]:
    """Crea P1 con Galicia, Reserva y Viaje (ARS 500.000) unida a Reserva."""
    p1 = _crear_usuario(db, "p1")
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(10, 0), tzinfo=TZ_ARGENTINA)

    galicia = Billetera(
        usuario_id=p1.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0,
    )
    db.add(galicia)
    db.flush()

    reserva = Billetera(
        usuario_id=p1.id,
        nombre="Reserva",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("30000.00"),
        saldo_actual=Decimal("30000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0 + timedelta(minutes=1),
    )
    db.add(reserva)
    db.commit()
    db.refresh(galicia)
    db.refresh(reserva)

    viaje = meta_service.crear_meta(
        db,
        p1.id,
        MetaCreate(
            nombre="Viaje",
            monto_objetivo=Decimal("500000.00"),
            moneda=Moneda.ARS,
        ),
    )
    metas_cuentas_service.unir_cuenta(db, p1.id, viaje.id, reserva.id, None)
    db.refresh(viaje)
    return p1, galicia, viaje


def test_mw3_simular_movimiento_usa_avance(db_sqlite: Session):
    """MW.3: simular-movimiento parte del avance de la meta con cuentas."""
    p1, galicia, viaje = _armar_viaje_con_reserva(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, p1)

    resp = client.get(
        f"/goals/{viaje.id}/simular-movimiento",
        params={
            "monto": "10000",
            "billetera_id": str(galicia.id),
            "tipo": "aporte",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert _dec(data["monto_actual_despues"]) == Decimal("40000.00")
    assert data["porcentaje_despues"] == 8


def _armar_escenario_pases(db: Session) -> dict:
    """Suma a _armar_viaje_con_reserva el resto de cuentas de P1 y los datos de P2."""
    p1, galicia, viaje = _armar_viaje_con_reserva(db)
    reserva = metas_cuentas_service.cuentas_de_meta(db, viaje.id)[0]
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(10, 0), tzinfo=TZ_ARGENTINA)

    galicia_usd = Billetera(
        usuario_id=p1.id,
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

    iol = Billetera(
        usuario_id=p1.id,
        nombre="IOL",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("200000.00"),
        saldo_actual=Decimal("200000.00"),
        entidad_id="iol",
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        fecha_creacion=t0 + timedelta(minutes=3),
    )
    db.add(iol)
    db.flush()

    plazo_fijo = Billetera(
        usuario_id=p1.id,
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
        fecha_creacion=t0 + timedelta(minutes=4),
    )
    db.add(plazo_fijo)
    db.flush()

    fondo_auto = Billetera(
        usuario_id=p1.id,
        nombre="Fondo auto",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("25000.00"),
        saldo_actual=Decimal("25000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0 + timedelta(minutes=5),
    )
    db.add(fondo_auto)
    db.commit()

    p2 = _crear_usuario(db, "p2")
    ajena_cuenta = Billetera(
        usuario_id=p2.id,
        nombre="Ajena",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("50000.00"),
        saldo_actual=Decimal("50000.00"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0 + timedelta(minutes=6),
    )
    db.add(ajena_cuenta)
    db.commit()
    ajena_meta = meta_service.crear_meta(
        db,
        p2.id,
        MetaCreate(
            nombre="Ajena",
            monto_objetivo=Decimal("100000.00"),
            moneda=Moneda.ARS,
        ),
    )

    for obj in (
        galicia,
        galicia_usd,
        reserva,
        iol,
        plazo_fijo,
        fondo_auto,
        ajena_cuenta,
        viaje,
        ajena_meta,
    ):
        db.refresh(obj)

    return {
        "p1": p1,
        "p2": p2,
        "galicia": galicia,
        "galicia_usd": galicia_usd,
        "reserva": reserva,
        "iol": iol,
        "plazo_fijo": plazo_fijo,
        "fondo_auto": fondo_auto,
        "viaje": viaje,
        "ajena_cuenta": ajena_cuenta,
        "ajena_meta": ajena_meta,
    }


def test_pa1_pase_aporte_mueve_saldos_y_crea_transferencia(db_sqlite: Session):
    """PA.1: aporte por pase mueve saldos y crea transferencia sin transacción ni movimiento."""
    esc = _armar_escenario_pases(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, esc["p1"])
    hoy = hoy_argentina()
    n_tr_antes, n_tx_antes, n_mm_antes, _ = _snapshot(db_sqlite)

    resp = client.post(
        f"/goals/{esc['viaje'].id}/pase",
        json={
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "monto": "10000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert Decimal(str(data["avance"])) == Decimal("40000.00")
    assert Decimal(str(data["monto_actual"])) == Decimal("0.00")

    db_sqlite.refresh(esc["galicia"])
    db_sqlite.refresh(esc["reserva"])
    db_sqlite.refresh(esc["viaje"])
    assert Decimal(str(esc["galicia"].saldo_actual)) == Decimal("90000.00")
    assert Decimal(str(esc["reserva"].saldo_actual)) == Decimal("40000.00")
    assert Decimal(str(esc["viaje"].aportes_en_cuentas)) == Decimal("0.00")

    n_tr_desp, n_tx_desp, n_mm_desp, _ = _snapshot(db_sqlite)
    assert n_tr_desp == n_tr_antes + 1
    assert n_tx_desp == n_tx_antes
    assert n_mm_desp == n_mm_antes

    tr = db_sqlite.execute(select(TransferenciaInterna)).scalar_one()
    assert tr.billetera_origen_id == esc["galicia"].id
    assert tr.billetera_destino_id == esc["reserva"].id
    assert Decimal(str(tr.monto)) == Decimal("10000.00")


def test_pa2_pase_retiro_despues_de_aporte(db_sqlite: Session):
    """PA.2: retiro por pase invierte origen y destino y actualiza avance y saldos."""
    esc = _armar_escenario_pases(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, esc["p1"])
    hoy = hoy_argentina()

    r1 = client.post(
        f"/goals/{esc['viaje'].id}/pase",
        json={
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "monto": "10000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert r1.status_code == 200, r1.text

    r2 = client.post(
        f"/goals/{esc['viaje'].id}/pase",
        json={
            "tipo": "retiro",
            "billetera_id": str(esc["galicia"].id),
            "monto": "5000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert r2.status_code == 200, r2.text
    data = r2.json()
    assert Decimal(str(data["avance"])) == Decimal("35000.00")

    db_sqlite.refresh(esc["galicia"])
    db_sqlite.refresh(esc["reserva"])
    assert Decimal(str(esc["reserva"].saldo_actual)) == Decimal("35000.00")
    assert Decimal(str(esc["galicia"].saldo_actual)) == Decimal("95000.00")

    trs = list(
        db_sqlite.execute(
            select(TransferenciaInterna).order_by(
                TransferenciaInterna.fecha_creacion
            )
        )
        .scalars()
        .all()
    )
    assert len(trs) == 2
    tr_retiro = trs[-1]
    assert tr_retiro.billetera_origen_id == esc["reserva"].id
    assert tr_retiro.billetera_destino_id == esc["galicia"].id
    assert Decimal(str(tr_retiro.monto)) == Decimal("5000.00")


def test_pa3_validaciones_pase_meta(db_sqlite: Session):
    """PA.3: todas las validaciones de pase sin guardar nada en errores 400/404/422."""
    esc = _armar_escenario_pases(db_sqlite)
    p1 = esc["p1"]
    client = _cliente_con_usuario(db_sqlite, p1)
    hoy = hoy_argentina()
    sola = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(
            nombre="Sola",
            monto_objetivo=Decimal("10000.00"),
            moneda=Moneda.ARS,
        ),
    )

    def _verificar_error(
        meta_id: uuid.UUID,
        payload: dict,
        status_esperado: int,
        mensaje_esperado: str | None,
    ) -> None:
        antes = _snapshot(db_sqlite)
        resp = client.post(f"/goals/{meta_id}/pase", json=payload)
        assert resp.status_code == status_esperado, resp.text
        if mensaje_esperado is not None:
            assert _mensaje_error(resp) == mensaje_esperado
        assert _snapshot(db_sqlite) == antes

    # Meta sin cuentas
    _verificar_error(
        sola.id,
        {
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        400,
        "Esta meta no tiene cuentas.",
    )
    # Billetera que ya pertenece a la meta
    _verificar_error(
        esc["viaje"].id,
        {
            "tipo": "aporte",
            "billetera_id": str(esc["reserva"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        400,
        "Esa cuenta ya es de esta meta.",
    )
    # Billetera ajena e inexistente
    for bid in (esc["ajena_cuenta"].id, uuid.uuid4()):
        _verificar_error(
            esc["viaje"].id,
            {
                "tipo": "aporte",
                "billetera_id": str(bid),
                "monto": "1000.00",
                "fecha": hoy.isoformat(),
            },
            404,
            "No se encontró esa cuenta.",
        )
    # cuenta_meta_id que no está unida a la meta
    _verificar_error(
        esc["viaje"].id,
        {
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "cuenta_meta_id": str(esc["iol"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        404,
        "Esa cuenta no está unida a esta meta.",
    )
    # Saldo insuficiente en retiro (usa nombre_visible). El aporte ya no se frena por saldo
    # (7.1 T4, decisión A del 17/12): lo prueba test_pa7.
    _verificar_error(
        esc["viaje"].id,
        {
            "tipo": "retiro",
            "billetera_id": str(esc["galicia"].id),
            "monto": "1000000.00",
            "fecha": hoy.isoformat(),
        },
        400,
        "No te alcanza el saldo de Galicia · Reserva.",
    )
    # Fechas fuera de rango (mañana y hace 3 años)
    for fecha_mala in (
        hoy + timedelta(days=1),
        hoy - relativedelta(years=3),
    ):
        _verificar_error(
            esc["viaje"].id,
            {
                "tipo": "aporte",
                "billetera_id": str(esc["galicia"].id),
                "monto": "1000.00",
                "fecha": fecha_mala.isoformat(),
            },
            422,
            None,
        )
    # Meta de P2
    _verificar_error(
        esc["ajena_meta"].id,
        {
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        404,
        "No se encontró esa meta.",
    )

    # Unir Plazo fijo a Viaje para probar ambigüedad de cuenta y bloqueo de plazo fijo
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, esc["viaje"].id, esc["plazo_fijo"].id, None
    )
    _verificar_error(
        esc["viaje"].id,
        {
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        400,
        "Elegí a qué cuenta de la meta va la plata.",
    )
    _verificar_error(
        esc["viaje"].id,
        {
            "tipo": "retiro",
            "billetera_id": str(esc["galicia"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        400,
        "Elegí de qué cuenta de la meta sale la plata.",
    )
    _verificar_error(
        esc["viaje"].id,
        {
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "cuenta_meta_id": str(esc["plazo_fijo"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        400,
        "Un plazo fijo no recibe ni manda plata hasta que vence.",
    )

    # PF 2 sin unir como cuenta de origen
    t_pf2 = datetime.combine(hoy, time(10, 10), tzinfo=TZ_ARGENTINA)
    pf2 = Billetera(
        usuario_id=p1.id,
        nombre="PF 2",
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
        fecha_creacion=t_pf2,
    )
    db_sqlite.add(pf2)
    db_sqlite.commit()
    db_sqlite.refresh(pf2)

    _verificar_error(
        esc["viaje"].id,
        {
            "tipo": "aporte",
            "billetera_id": str(pf2.id),
            "cuenta_meta_id": str(esc["reserva"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
        400,
        "Un plazo fijo no recibe ni manda plata hasta que vence.",
    )

    # Aporte válido eligiendo Reserva con 2 cuentas en la meta
    resp_ok = client.post(
        f"/goals/{esc['viaje'].id}/pase",
        json={
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "cuenta_meta_id": str(esc["reserva"].id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert resp_ok.status_code == 200, resp_ok.text
    db_sqlite.refresh(esc["reserva"])
    assert Decimal(str(esc["reserva"].saldo_actual)) == Decimal("31000.00")


def test_pa4_pase_otra_moneda(db_sqlite: Session):
    """PA.4: pase desde cuenta en dólares con monto_destino y error sin conversión."""
    esc = _armar_escenario_pases(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, esc["p1"])
    hoy = hoy_argentina()

    antes_err = _snapshot(db_sqlite)
    resp_err = client.post(
        f"/goals/{esc['viaje'].id}/pase",
        json={
            "tipo": "aporte",
            "billetera_id": str(esc["galicia_usd"].id),
            "monto": "10.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert resp_err.status_code == 400, resp_err.text
    assert (
        _mensaje_error(resp_err)
        == "Ingresá cuánto entró en la billetera de destino."
    )
    assert _snapshot(db_sqlite) == antes_err

    resp_ok = client.post(
        f"/goals/{esc['viaje'].id}/pase",
        json={
            "tipo": "aporte",
            "billetera_id": str(esc["galicia_usd"].id),
            "monto": "10.00",
            "monto_destino": "15000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert resp_ok.status_code == 200, resp_ok.text
    data = resp_ok.json()
    assert Decimal(str(data["avance"])) == Decimal("45000.00")

    db_sqlite.refresh(esc["galicia_usd"])
    db_sqlite.refresh(esc["reserva"])
    assert Decimal(str(esc["galicia_usd"].saldo_actual)) == Decimal("40.00")
    assert Decimal(str(esc["reserva"].saldo_actual)) == Decimal("45000.00")


def test_pa5_pase_sincroniza_estado_completada_y_activa(db_sqlite: Session):
    """PA.5: aporte completa la meta y retiro la vuelve a activa."""
    p1 = _crear_usuario(db_sqlite, "p1_pa5")
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(10, 0), tzinfo=TZ_ARGENTINA)

    galicia = Billetera(
        usuario_id=p1.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0,
    )
    db_sqlite.add(galicia)
    db_sqlite.flush()

    reserva = Billetera(
        usuario_id=p1.id,
        nombre="Reserva",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("30000.00"),
        saldo_actual=Decimal("30000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0 + timedelta(minutes=1),
    )
    db_sqlite.add(reserva)
    db_sqlite.commit()

    chica = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(
            nombre="Chica",
            monto_objetivo=Decimal("32000.00"),
            moneda=Moneda.ARS,
        ),
    )
    metas_cuentas_service.unir_cuenta(db_sqlite, p1.id, chica.id, reserva.id, None)
    db_sqlite.refresh(chica)
    assert chica.estado == EstadoMeta.ACTIVA

    client = _cliente_con_usuario(db_sqlite, p1)
    r_ap = client.post(
        f"/goals/{chica.id}/pase",
        json={
            "tipo": "aporte",
            "billetera_id": str(galicia.id),
            "monto": "2000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert r_ap.status_code == 200, r_ap.text
    assert r_ap.json()["estado"] == "completada"
    db_sqlite.refresh(chica)
    assert chica.estado == EstadoMeta.COMPLETADA

    r_ret = client.post(
        f"/goals/{chica.id}/pase",
        json={
            "tipo": "retiro",
            "billetera_id": str(galicia.id),
            "monto": "1000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert r_ret.status_code == 200, r_ret.text
    assert r_ret.json()["estado"] == "activa"
    db_sqlite.refresh(chica)
    assert chica.estado == EstadoMeta.ACTIVA


def test_pa6_pase_idempotencia(db_sqlite: Session):
    """PA.6: dos POST iguales con la misma Idempotency-Key operan una sola vez."""
    esc = _armar_escenario_pases(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, esc["p1"])
    hoy = hoy_argentina()
    clave = str(uuid.uuid4())
    payload = {
        "tipo": "aporte",
        "billetera_id": str(esc["galicia"].id),
        "monto": "10000.00",
        "fecha": hoy.isoformat(),
    }
    headers = {"Idempotency-Key": clave}

    r1 = client.post(
        f"/goals/{esc['viaje'].id}/pase", json=payload, headers=headers
    )
    r2 = client.post(
        f"/goals/{esc['viaje'].id}/pase", json=payload, headers=headers
    )
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r1.json() == r2.json()

    n_tr = db_sqlite.execute(
        select(func.count(TransferenciaInterna.id))
    ).scalar_one()
    assert n_tr == 1
    db_sqlite.refresh(esc["galicia"])
    db_sqlite.refresh(esc["reserva"])
    assert Decimal(str(esc["galicia"].saldo_actual)) == Decimal("90000.00")
    assert Decimal(str(esc["reserva"].saldo_actual)) == Decimal("40000.00")


def test_mw1_aporte_web_bloqueado_con_cuentas_y_permitido_sin_cuentas(
    db_sqlite: Session,
):
    """MW.1: aporte web a meta con cuentas da 400; en meta sin cuentas da 200."""
    esc = _armar_escenario_pases(db_sqlite)
    p1 = esc["p1"]
    client = _cliente_con_usuario(db_sqlite, p1)
    hoy = hoy_argentina()

    antes = _snapshot(db_sqlite)
    r_bloq = client.post(
        f"/goals/{esc['viaje'].id}/movimientos",
        json={
            "tipo": "aporte",
            "monto": "1000.00",
            "moneda_movimiento": "ARS",
            "billetera_id": str(esc["galicia"].id),
            "fecha": hoy.isoformat(),
        },
    )
    assert r_bloq.status_code == 400, r_bloq.text
    assert (
        _mensaje_error(r_bloq)
        == "Esta meta tiene cuentas. Pasá la plata a una de ellas."
    )
    assert _snapshot(db_sqlite) == antes

    sola = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(
            nombre="Sola",
            monto_objetivo=Decimal("10000.00"),
            moneda=Moneda.ARS,
        ),
    )
    r_ok = client.post(
        f"/goals/{sola.id}/movimientos",
        json={
            "tipo": "aporte",
            "monto": "1000.00",
            "moneda_movimiento": "ARS",
            "billetera_id": str(esc["galicia"].id),
            "fecha": hoy.isoformat(),
        },
    )
    assert r_ok.status_code == 200, r_ok.text


def test_mw2_retiro_web_tope_aportado_fuera_y_servicio_sigue_libre(
    db_sqlite: Session,
):
    """MW.2: retiro web topeado a aportado_fuera y servicio sin bloqueo para WhatsApp."""
    esc = _armar_escenario_pases(db_sqlite)
    p1 = esc["p1"]
    galicia = esc["galicia"]
    fondo_auto = esc["fondo_auto"]
    hoy = hoy_argentina()

    auto = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(
            nombre="Auto",
            monto_objetivo=Decimal("100000.00"),
            moneda=Moneda.ARS,
        ),
    )
    meta_service.registrar_movimiento(
        db_sqlite,
        p1.id,
        auto.id,
        MovimientoMetaCreate(
            tipo=TipoMovimientoMeta.APORTE,
            monto=Decimal("40000.00"),
            moneda_movimiento=Moneda.ARS,
            billetera_id=galicia.id,
            fecha=hoy,
        ),
    )
    metas_cuentas_service.unir_cuenta(
        db_sqlite, p1.id, auto.id, fondo_auto.id, True
    )
    db_sqlite.refresh(auto)

    client = _cliente_con_usuario(db_sqlite, p1)
    antes_err = _snapshot(db_sqlite)
    r_err = client.post(
        f"/goals/{auto.id}/movimientos",
        json={
            "tipo": "retiro",
            "monto": "20000.00",
            "moneda_movimiento": "ARS",
            "billetera_id": str(galicia.id),
            "fecha": hoy.isoformat(),
        },
    )
    assert r_err.status_code == 400, r_err.text
    assert (
        _mensaje_error(r_err)
        == "Para sacar más, pasá la plata desde una cuenta de la meta."
    )
    assert _snapshot(db_sqlite) == antes_err

    r_ok = client.post(
        f"/goals/{auto.id}/movimientos",
        json={
            "tipo": "retiro",
            "monto": "15000.00",
            "moneda_movimiento": "ARS",
            "billetera_id": str(galicia.id),
            "fecha": hoy.isoformat(),
        },
    )
    assert r_ok.status_code == 200, r_ok.text

    db_sqlite.refresh(auto)
    assert Decimal(str(auto.monto_actual)) == Decimal("25000.00")
    assert Decimal(str(auto.aportes_en_cuentas)) == Decimal("25000.00")

    r_get = client.get(f"/goals/{auto.id}")
    assert r_get.status_code == 200, r_get.text
    data_auto = r_get.json()
    assert Decimal(str(data_auto["avance"])) == Decimal("25000.00")
    assert Decimal(str(data_auto["aportado_fuera"])) == Decimal("0.00")

    # Control de servicio: meta_service.registrar_movimiento sigue permitiendo aportar
    mov = meta_service.registrar_movimiento(
        db_sqlite,
        p1.id,
        esc["viaje"].id,
        MovimientoMetaCreate(
            tipo=TipoMovimientoMeta.APORTE,
            monto=Decimal("1000.00"),
            moneda_movimiento=Moneda.ARS,
            billetera_id=galicia.id,
            fecha=hoy,
        ),
    )
    assert mov.id is not None


def test_pa7_aporte_sin_saldo_no_se_frena(db_sqlite: Session):
    """PA.7 (7.1 T4, decisión A): aportar más de lo que tiene la cuenta pasa y la deja en negativo."""
    esc = _armar_escenario_pases(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, esc["p1"])
    hoy = hoy_argentina()
    resp = client.post(
        f"/goals/{esc['viaje'].id}/pase",
        json={
            "tipo": "aporte",
            "billetera_id": str(esc["galicia"].id),
            "monto": "1000000.00",
            "fecha": hoy.isoformat(),
        },
    )
    assert resp.status_code == 200, resp.text
    db_sqlite.refresh(esc["galicia"])
    db_sqlite.refresh(esc["reserva"])
    assert Decimal(str(esc["galicia"].saldo_actual)) == Decimal("-900000.00")
    assert Decimal(str(esc["reserva"].saldo_actual)) == Decimal("1030000.00")


def test_pa8_aporte_sin_cuentas_sin_saldo_no_se_frena(db_sqlite: Session):
    """PA.8 (7.1 T4, decisión A): en una meta sin cuentas el aporte tampoco se frena por saldo."""
    p1, galicia, _viaje = _armar_viaje_con_reserva(db_sqlite)
    hoy = hoy_argentina()
    sola = meta_service.crear_meta(
        db_sqlite,
        p1.id,
        MetaCreate(nombre="Sola", monto_objetivo=Decimal("500000.00"), moneda=Moneda.ARS),
    )
    mov = meta_service.registrar_movimiento(
        db_sqlite,
        p1.id,
        sola.id,
        MovimientoMetaCreate(
            tipo=TipoMovimientoMeta.APORTE,
            monto=Decimal("150000.00"),
            moneda_movimiento=Moneda.ARS,
            billetera_id=galicia.id,
            fecha=hoy,
        ),
    )
    assert mov.id is not None
    db_sqlite.refresh(galicia)
    db_sqlite.refresh(sola)
    assert Decimal(str(galicia.saldo_actual)) == Decimal("-50000.00")
    assert Decimal(str(sola.monto_actual)) == Decimal("150000.00")
