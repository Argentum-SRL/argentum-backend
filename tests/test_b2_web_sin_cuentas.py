"""Tests de la parte W (fase_b2_numeros_bien): la web no hace cuentas (W1 a W15.1)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
import uuid
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.meta import EstadoMeta, Meta
from app.models.movimiento_meta import MovimientoMeta, TipoMovimientoMeta
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import AuthProvider, Moneda, Usuario
from app.routers import grupos_cuotas as grupos_cuotas_router
from app.schemas.meta import MetaRead
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.schemas.presupuesto import PeriodoPresupuestoResponse
from app.schemas.suscripcion import SuscripcionCreate
from app.services import (
    cobro_suscripcion_service,
    dashboard_service,
    meta_service,
    patrones_service,
    suscripcion_service,
    tarjeta_service,
    transferencia_service,
)

HOY_FIJO = date(2026, 11, 15)


@pytest.fixture(autouse=True)
def _setup_sqlite(monkeypatch):
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_processor = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        proc = orig_uuid_processor(self, dialect)
        if proc is None:
            return None

        def _proc(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return _proc

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    sqlite3.register_adapter(date, lambda d: d.isoformat())
    monkeypatch.setattr(meta_service, "hoy_argentina", lambda: HOY_FIJO)
    monkeypatch.setattr(suscripcion_service, "hoy_argentina", lambda: HOY_FIJO)
    monkeypatch.setattr(tarjeta_service, "hoy_argentina", lambda: HOY_FIJO)
    monkeypatch.setattr(dashboard_service, "hoy_argentina", lambda: HOY_FIJO)
    yield
    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SL = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SL()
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
        engine.dispose()


def _client_para(db: Session, usuario: Usuario):
    prev_db = app.dependency_overrides.get(get_db)
    prev_user = app.dependency_overrides.get(get_current_user)

    def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: usuario

    def _restaurar():
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = prev_user

    return TestClient(app), _restaurar


def _crear_usuario(db: Session, sufijo: str = "w") -> Usuario:
    u = Usuario(
        id=uuid4(),
        nombre="Tester W",
        email=f"w_{sufijo}_{uuid4().hex[:6]}@test.com",
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
        tipo_dolar="blue",
    )
    db.add(u)
    db.commit()
    return u


def _crear_billetera(
    db: Session,
    u_id: uuid.UUID,
    nombre: str,
    moneda: Moneda,
    saldo: Decimal,
    estado: EstadoBilletera = EstadoBilletera.ACTIVA,
) -> Billetera:
    b = Billetera(
        id=uuid4(),
        usuario_id=u_id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo,
        saldo_actual=saldo,
        estado=estado,
    )
    db.add(b)
    db.commit()
    return b


def test_w1_simular_movimiento_meta_coincide_con_guardado(db: Session, monkeypatch):
    """
    W1: Simulación de aporte en ARS a meta en USD coincide al centavo con el guardado.

    Cálculo a mano:
    - Meta USD: objetivo 500.00, actual 100.00.
    - Cotización blue del día: promedio 1250.00.
    - Aporte 25.000 ARS -> 25.000 / 1250 = 20.00 USD exactos.
    - monto_actual_despues = 100.00 + 20.00 = 120.00 USD.
    - porcentaje_despues = round(120 / 500 * 100) = 24%.
    """
    u = _crear_usuario(db, "w1")
    b_ars = _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("100000.00"))
    b_usd = _crear_billetera(db, u.id, "Caja USD", Moneda.USD, Decimal("500.00"))
    db.add(
        CotizacionDolar(
            tipo="blue",
            fecha=HOY_FIJO,
            compra=Decimal("1240.00"),
            venta=Decimal("1260.00"),
            promedio=Decimal("1250.00"),
        )
    )
    meta = Meta(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Viaje",
        monto_objetivo=Decimal("500.00"),
        monto_actual=Decimal("100.00"),
        moneda=Moneda.USD,
        estado=EstadoMeta.ACTIVA,
    )
    db.add(meta)
    db.flush()
    db.add(
        MovimientoMeta(
            id=uuid4(),
            meta_id=meta.id,
            tipo=TipoMovimientoMeta.APORTE,
            monto=Decimal("100.00"),
            moneda_movimiento=Moneda.USD,
            billetera_id=b_usd.id,
            fecha=HOY_FIJO,
        )
    )
    db.commit()

    # Evitar llamada externa a API de dólar: usar la cotización en BD (1250.00)
    from app.services import dolar_service
    monkeypatch.setattr(
        dolar_service, "get_cotizaciones_dolar", lambda: {"cotizaciones": {}}
    )

    client, restaurar = _client_para(db, u)
    try:
        r = client.get(
            f"/goals/{meta.id}/simular-movimiento",
            params={
                "monto": "25000",
                "billetera_id": str(b_ars.id),
                "tipo": "aporte",
            },
        )
        assert r.status_code == 200
        sim = r.json()
        assert Decimal(str(sim["cotizacion"])) == Decimal("1250.00")
        assert Decimal(str(sim["monto_en_moneda_meta"])) == Decimal("20.00")
        assert Decimal(str(sim["monto_actual_despues"])) == Decimal("120.00")
        assert sim["porcentaje_despues"] == 24

        # Guardar el mismo movimiento y comprobar igualdad exacta
        meta_service.registrar_movimiento(
            db,
            u.id,
            meta.id,
            MovimientoMetaCreate(
                tipo=TipoMovimientoMeta.APORTE,
                monto=Decimal("25000.00"),
                moneda_movimiento=Moneda.ARS,
                cotizacion_usada=Decimal(str(sim["cotizacion"])),
                billetera_id=b_ars.id,
                fecha=HOY_FIJO,
            ),
        )
        db.refresh(meta)
        assert meta.monto_actual == Decimal(str(sim["monto_actual_despues"]))
    finally:
        restaurar()


def test_w2_periodo_presupuesto_restante_y_excedido():
    """
    W2: PeriodoPresupuestoResponse calcula restante y excedido con Decimal HALF_UP.
    - Caso bajo límite: limite 100.000, usado 35.400 -> restante 64.600, excedido 0.
    - Caso superado: limite 50.000, usado 62.350 -> restante 0, excedido 12.350.
    """
    p_ok = PeriodoPresupuestoResponse(
        id=uuid4(),
        presupuesto_id=uuid4(),
        fecha_inicio=date(2026, 11, 1),
        fecha_fin=date(2026, 11, 30),
        monto_limite=Decimal("100000.00"),
        monto_usado=Decimal("35400.00"),
        superado=False,
        porcentaje_usado=35.4,
        dias_restantes=15,
    )
    assert p_ok.restante == Decimal("64600.00")
    assert p_ok.excedido == Decimal("0.00")

    p_exc = PeriodoPresupuestoResponse(
        id=uuid4(),
        presupuesto_id=uuid4(),
        fecha_inicio=date(2026, 11, 1),
        fecha_fin=date(2026, 11, 30),
        monto_limite=Decimal("50000.00"),
        monto_usado=Decimal("62350.00"),
        superado=True,
        porcentaje_usado=124.7,
        dias_restantes=15,
    )
    assert p_exc.restante == Decimal("0.00")
    assert p_exc.excedido == Decimal("12350.00")


def test_w3_simular_suscripcion_coincide_con_guardado_y_cobro(db: Session):
    """
    W3: GET /suscripciones/simular coincide con costo mensual guardado y con cobro en ARS.

    Cálculo a mano:
    - Monto 100.00 USD anual -> 100 / 12 = 8.3333... -> HALF_UP = 8.33 USD/mes.
    - Cotización tarjeta 1500.00 -> equivalente ARS = 100.00 * 1500.00 = 150000.00 ARS.
    """
    u = _crear_usuario(db, "w3")
    b_ars = _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("500000.00"))
    cat = Categoria(id=uuid4(), nombre="Servicios", tipo=TipoCategoria.EGRESO)
    db.add(cat)
    db.add(
        CotizacionDolar(
            tipo="tarjeta",
            fecha=HOY_FIJO,
            compra=Decimal("1490.00"),
            venta=Decimal("1510.00"),
            promedio=Decimal("1500.00"),
        )
    )
    db.commit()

    client, restaurar = _client_para(db, u)
    try:
        r = client.get(
            "/suscripciones/simular",
            params={"monto": "100", "moneda": "USD", "frecuencia": "anual"},
        )
        assert r.status_code == 200
        sim = r.json()
        assert Decimal(str(sim["monto_por_mes"])) == Decimal("8.33")
        assert sim["equivalente"] == {"moneda": "ARS", "monto": 150000.0}
        assert Decimal(str(sim["cotizacion"])) == Decimal("1500.00")

        # Crear suscripción y verificar que costo_mensual_equivalente y el cobro coinciden
        s = suscripcion_service.crear_suscripcion(
            db,
            u.id,
            SuscripcionCreate(
                nombre="Cloud Anual",
                monto=Decimal("100.00"),
                moneda="USD",
                frecuencia="anual",
                proximo_cobro=HOY_FIJO,
                billetera_id=b_ars.id,
                categoria_id=cat.id,
            ),
        )
        det = suscripcion_service.obtener_suscripcion_detalle(db, u.id, s.id)
        assert det.costo_mensual_equivalente == Decimal(str(sim["monto_por_mes"]))

        cobrado = cobro_suscripcion_service._cobrar_suscripcion(db, s, HOY_FIJO)
        assert cobrado is True
        db.commit()
        tx = (
            db.query(Transaccion)
            .filter(Transaccion.suscripcion_id == s.id)
            .first()
        )
        assert tx is not None
        assert tx.monto == Decimal(str(sim["equivalente"]["monto"]))
    finally:
        restaurar()


def test_w3_simular_suscripcion_moneda_eur_devuelve_400(db: Session):
    """B4: GET /suscripciones/simular con moneda=EUR devuelve 400 en formato único."""
    u = _crear_usuario(db, "w3_eur")
    client, restaurar = _client_para(db, u)
    try:
        r = client.get(
            "/suscripciones/simular",
            params={"monto": "100", "moneda": "EUR", "frecuencia": "mensual"},
        )
        assert r.status_code == 400
        assert r.json() == {
            "success": False,
            "error": {
                "code": "BAD_REQUEST",
                "message": "Elegí pesos o dólares.",
            },
        }
    finally:
        restaurar()


def _agregar_cuota(
    db: Session,
    u_id: uuid.UUID,
    b_id: uuid.UUID,
    t_id: uuid.UUID,
    g_id: uuid.UUID,
    numero: int,
    monto: Decimal,
    moneda: Moneda,
    venc: date,
    pagada: bool = False,
):
    tx_h = Transaccion(
        id=uuid4(), usuario_id=u_id, billetera_id=b_id, tarjeta_id=t_id,
        tipo=TipoTransaccion.EGRESO, monto=monto, moneda=moneda,
        fecha=venc, metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL, es_cuota_hija=True,
        grupo_cuotas_id=g_id, descripcion=f"Cuota {numero}",
    )
    db.add(tx_h)
    db.flush()
    db.add(
        Cuota(
            grupo_id=g_id, transaccion_id=tx_h.id, numero_cuota=numero,
            monto_proyectado=monto, fecha_vencimiento=venc, pagada=pagada,
        )
    )


def test_w4_presion_futura_filtra_y_totaliza_por_tarjeta(db: Session):
    """
    W4: calcular_presion_futura filtra por tarjeta_id y devuelve totales del servidor.
    - Tarjeta A: 10.000 (dic) + 10.000 (ene) = 20.000 ARS.
    - Tarjeta B: 5.000 (dic) = 5.000 ARS.
    - Total general = 25.000; solo tarjeta A = 20.000.
    """
    u = _crear_usuario(db, "w4")
    b = _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("100000.00"))
    t_a = TarjetaCredito(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, nombre="Visa A",
        red=RedTarjeta.VISA, moneda=Moneda.ARS, dia_cierre=20, dia_vencimiento=5,
        estado=EstadoTarjeta.ACTIVA,
    )
    t_b = TarjetaCredito(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, nombre="Master B",
        red=RedTarjeta.MASTERCARD, moneda=Moneda.ARS, dia_cierre=20, dia_vencimiento=5,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add_all([t_a, t_b])
    db.flush()

    tx_a = Transaccion(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, tarjeta_id=t_a.id,
        tipo=TipoTransaccion.EGRESO, monto=Decimal("20000.00"), moneda=Moneda.ARS,
        fecha=HOY_FIJO, metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL, es_padre_cuotas=True, descripcion="Compra A",
    )
    tx_b = Transaccion(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, tarjeta_id=t_b.id,
        tipo=TipoTransaccion.EGRESO, monto=Decimal("5000.00"), moneda=Moneda.ARS,
        fecha=HOY_FIJO, metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL, es_padre_cuotas=True, descripcion="Compra B",
    )
    db.add_all([tx_a, tx_b])
    db.flush()

    g_a = GrupoCuotas(
        id=uuid4(), usuario_id=u.id, transaccion_padre_id=tx_a.id,
        tarjeta_id=t_a.id, descripcion="Compra A",
        monto_total=Decimal("20000.00"), total_financiado=Decimal("20000.00"),
        cantidad_cuotas=2, moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.ACTIVO,
    )
    g_b = GrupoCuotas(
        id=uuid4(), usuario_id=u.id, transaccion_padre_id=tx_b.id,
        tarjeta_id=t_b.id, descripcion="Compra B",
        monto_total=Decimal("5000.00"), total_financiado=Decimal("5000.00"),
        cantidad_cuotas=1, moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.ACTIVO,
    )
    db.add_all([g_a, g_b])
    db.flush()
    _agregar_cuota(
        db, u.id, b.id, t_a.id, g_a.id, 1,
        Decimal("10000.00"), Moneda.ARS, date(2026, 12, 5),
    )
    _agregar_cuota(
        db, u.id, b.id, t_a.id, g_a.id, 2,
        Decimal("10000.00"), Moneda.ARS, date(2027, 1, 5),
    )
    _agregar_cuota(
        db, u.id, b.id, t_b.id, g_b.id, 1,
        Decimal("5000.00"), Moneda.ARS, date(2026, 12, 5),
    )
    db.commit()

    todo = tarjeta_service.calcular_presion_futura(db, u, meses=6)
    assert todo["total_comprometido"]["ars"] == 25000.0

    solo_a = tarjeta_service.calcular_presion_futura(
        db, u, meses=6, tarjeta_id=t_a.id
    )
    assert solo_a["total_comprometido"]["ars"] == 20000.0
    assert len(solo_a["meses"]) == 2
    assert solo_a["meses"][0]["total"]["ars"] == 10000.0


def test_w5_totales_grupos_cuotas_por_moneda(db: Session):
    """
    W5: GET /grupos-cuotas/totales suma cuota_mensual y deuda_pendiente por moneda.
    - Grupo ARS activo: 3 cuotas de 10.000 (1 pagada, 2 pendientes) -> cuota 10k, deuda 20k.
    - Grupo USD activo: 2 cuotas de 50 (2 pendientes) -> cuota 50, deuda 100.
    - Grupo ARS cancelado: excluido.
    """
    u = _crear_usuario(db, "w5")
    b = _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("100000.00"))
    t = TarjetaCredito(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, nombre="Visa",
        red=RedTarjeta.VISA, moneda=Moneda.ARS, dia_cierre=20, dia_vencimiento=5,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(t)
    db.flush()

    tx_ars = Transaccion(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, tarjeta_id=t.id,
        tipo=TipoTransaccion.EGRESO, monto=Decimal("30000.00"), moneda=Moneda.ARS,
        fecha=HOY_FIJO, metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL, es_padre_cuotas=True, descripcion="Tele",
    )
    tx_usd = Transaccion(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, tarjeta_id=t.id,
        tipo=TipoTransaccion.EGRESO, monto=Decimal("100.00"), moneda=Moneda.USD,
        fecha=HOY_FIJO, metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL, es_padre_cuotas=True, descripcion="Hotel",
    )
    tx_canc = Transaccion(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, tarjeta_id=t.id,
        tipo=TipoTransaccion.EGRESO, monto=Decimal("9000.00"), moneda=Moneda.ARS,
        fecha=HOY_FIJO, metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL, es_padre_cuotas=True, descripcion="Cancelada",
    )
    db.add_all([tx_ars, tx_usd, tx_canc])
    db.flush()

    g_ars = GrupoCuotas(
        id=uuid4(), usuario_id=u.id, transaccion_padre_id=tx_ars.id,
        tarjeta_id=t.id, descripcion="Tele",
        monto_total=Decimal("30000.00"), total_financiado=Decimal("30000.00"),
        cantidad_cuotas=3, moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.ACTIVO,
    )
    g_usd = GrupoCuotas(
        id=uuid4(), usuario_id=u.id, transaccion_padre_id=tx_usd.id,
        tarjeta_id=t.id, descripcion="Hotel",
        monto_total=Decimal("100.00"), total_financiado=Decimal("100.00"),
        cantidad_cuotas=2, moneda=Moneda.USD,
        estado=EstadoGrupoCuotas.ACTIVO,
    )
    g_canc = GrupoCuotas(
        id=uuid4(), usuario_id=u.id, transaccion_padre_id=tx_canc.id,
        tarjeta_id=t.id, descripcion="Cancelada",
        monto_total=Decimal("9000.00"), total_financiado=Decimal("9000.00"),
        cantidad_cuotas=1, moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.CANCELADO,
    )
    db.add_all([g_ars, g_usd, g_canc])
    db.flush()
    _agregar_cuota(
        db, u.id, b.id, t.id, g_ars.id, 1,
        Decimal("10000.00"), Moneda.ARS, date(2026, 11, 5), pagada=True,
    )
    _agregar_cuota(
        db, u.id, b.id, t.id, g_ars.id, 2,
        Decimal("10000.00"), Moneda.ARS, date(2026, 12, 5),
    )
    _agregar_cuota(
        db, u.id, b.id, t.id, g_ars.id, 3,
        Decimal("10000.00"), Moneda.ARS, date(2027, 1, 5),
    )
    _agregar_cuota(
        db, u.id, b.id, t.id, g_usd.id, 1,
        Decimal("50.00"), Moneda.USD, date(2026, 12, 5),
    )
    _agregar_cuota(
        db, u.id, b.id, t.id, g_usd.id, 2,
        Decimal("50.00"), Moneda.USD, date(2027, 1, 5),
    )
    _agregar_cuota(
        db, u.id, b.id, t.id, g_canc.id, 1,
        Decimal("9000.00"), Moneda.ARS, date(2026, 12, 5),
    )
    db.commit()

    tot = grupos_cuotas_router.calcular_totales_grupos_cuotas(db, u.id)
    assert tot["ARS"] == {
        "cuota_mensual": Decimal("10000.00"),
        "deuda_pendiente": Decimal("20000.00"),
    }
    assert tot["USD"] == {
        "cuota_mensual": Decimal("50.00"),
        "deuda_pendiente": Decimal("100.00"),
    }


def test_w6_totales_transferencias_con_filtros(db: Session):
    """
    W6: GET /transferencias/totales porta exactamente fecha, billetera, cuentas/fx y búsqueda.
    - T1 (10/11): Galicia ARS -> MP ARS, 15.000 ARS, nota "alquiler" (cuentas)
    - T2 (12/11): Galicia ARS -> Caja USD, 120.000 ARS -> 100 USD, nota "ahorro" (fx)
    - T3 (01/10): Caja USD -> MP USD, 50 USD (fuera del rango nov)
    """
    u = _crear_usuario(db, "w6")
    b_gal = _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("500000.00"))
    b_mp = _crear_billetera(db, u.id, "Mercado Pago", Moneda.ARS, Decimal("100000.00"))
    b_usd1 = _crear_billetera(db, u.id, "Caja USD", Moneda.USD, Decimal("500.00"))
    b_usd2 = _crear_billetera(db, u.id, "MP USD", Moneda.USD, Decimal("200.00"))

    db.add_all([
        TransferenciaInterna(
            usuario_id=u.id, billetera_origen_id=b_gal.id, billetera_destino_id=b_mp.id,
            monto=Decimal("15000.00"), moneda=Moneda.ARS,
            monto_origen=Decimal("15000.00"), moneda_origen=Moneda.ARS,
            monto_destino=Decimal("15000.00"), moneda_destino=Moneda.ARS,
            fecha=date(2026, 11, 10), notas="alquiler",
        ),
        TransferenciaInterna(
            usuario_id=u.id, billetera_origen_id=b_gal.id, billetera_destino_id=b_usd1.id,
            monto=Decimal("120000.00"), moneda=Moneda.ARS,
            monto_origen=Decimal("120000.00"), moneda_origen=Moneda.ARS,
            monto_destino=Decimal("100.00"), moneda_destino=Moneda.USD,
            cotizacion=Decimal("1200.00"), fecha=date(2026, 11, 12), notas="ahorro",
        ),
        TransferenciaInterna(
            usuario_id=u.id, billetera_origen_id=b_usd1.id, billetera_destino_id=b_usd2.id,
            monto=Decimal("50.00"), moneda=Moneda.USD,
            monto_origen=Decimal("50.00"), moneda_origen=Moneda.USD,
            monto_destino=Decimal("50.00"), moneda_destino=Moneda.USD,
            fecha=date(2026, 10, 1), notas="octubre",
        ),
    ])
    db.commit()

    # Todos sin filtro: 135.000 ARS y 50 USD
    t_all = transferencia_service.obtener_totales_transferencias(db, u.id)
    assert t_all == {"total_ars": Decimal("135000.00"), "total_usd": Decimal("50.00")}

    # Solo cuentas en noviembre: 15.000 ARS, 0 USD
    t_ctas = transferencia_service.obtener_totales_transferencias(
        db, u.id, desde=date(2026, 11, 1), hasta=date(2026, 11, 30),
        tipo_operacion="cuentas",
    )
    assert t_ctas == {"total_ars": Decimal("15000.00"), "total_usd": Decimal("0.00")}

    # Solo fx con búsqueda "ahorro": 120.000 ARS
    t_fx = transferencia_service.obtener_totales_transferencias(
        db, u.id, tipo_operacion="fx", busqueda="ahorro"
    )
    assert t_fx == {"total_ars": Decimal("120000.00"), "total_usd": Decimal("0.00")}


def test_w7_totales_billeteras_activas_y_equivalente(db: Session, monkeypatch):
    """
    W7: GET /billeteras/totales suma solo activas y usa la cotización del dashboard.
    - Activas: 50.000 ARS + 25.000 ARS = 75.000 ARS; 100 USD.
    - Archivada: 999.000 ARS (excluida).
    - Cotización venta 1.200 -> equivalente = 75.000 + 100 * 1.200 = 195.000,00.
    """
    u = _crear_usuario(db, "w7")
    _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("50000.00"))
    _crear_billetera(db, u.id, "MP", Moneda.ARS, Decimal("25000.00"))
    _crear_billetera(db, u.id, "Caja USD", Moneda.USD, Decimal("100.00"))
    _crear_billetera(
        db, u.id, "Vieja", Moneda.ARS, Decimal("999000.00"),
        estado=EstadoBilletera.ARCHIVADA,
    )
    monkeypatch.setattr(
        dashboard_service, "get_cotizacion_usuario", lambda _u: {"venta": 1200.0}
    )

    client, restaurar = _client_para(db, u)
    try:
        r = client.get("/billeteras/totales")
        assert r.status_code == 200
        body = r.json()
        assert Decimal(str(body["total_ars"])) == Decimal("75000.00")
        assert Decimal(str(body["total_usd"])) == Decimal("100.00")
        assert Decimal(str(body["cotizacion_usd"])) == Decimal("1200.00")
        assert Decimal(str(body["equivalente_total"])) == Decimal("195000.00")
    finally:
        restaurar()


def test_w8_dashboard_gastos_por_categoria_total_y_resto(db: Session):
    """
    W8: gastos_por_categoria devuelve total y resto (top 5 + resto cuando hay > 6).
    - 7 categorías con montos: 50k, 40k, 30k, 20k, 10k, 6k, 4k -> total = 160.000.
    - Top 5 suman 150.000; resto = 2 categorías (6k + 4k = 10.000).
    - porcentaje resto = round(10.000 / 160.000 * 100) = round(6.25) = 6%.
    """
    u = _crear_usuario(db, "w8")
    b = _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("500000.00"))
    montos = [50000, 40000, 30000, 20000, 10000, 6000, 4000]
    for i, m in enumerate(montos):
        c = Categoria(id=uuid4(), nombre=f"Cat {i}", tipo=TipoCategoria.EGRESO)
        db.add(c)
        db.flush()
        db.add(
            Transaccion(
                id=uuid4(), usuario_id=u.id, billetera_id=b.id, categoria_id=c.id,
                tipo=TipoTransaccion.EGRESO, monto=Decimal(str(m)), moneda=Moneda.ARS,
                fecha=HOY_FIJO, metodo_pago=MetodoPago.DEBITO,
                origen=OrigenTransaccion.MANUAL, descripcion=f"Gasto {i}",
            )
        )
    db.commit()

    res = dashboard_service.get_dashboard_resumen(db, u)
    gc = res["gastos_por_categoria"]
    assert gc["total_ars"] == Decimal("160000.00")
    assert gc["resto_ars"] == {
        "cantidad": 2,
        "monto": Decimal("10000.00"),
        "porcentaje": 6,
    }
    assert gc["total_usd"] == Decimal("0.00")
    assert gc["resto_usd"] is None


def test_w9_patrones_totales_por_seccion_y_moneda(db: Session, monkeypatch):
    """
    W9: PatronesResumenResponse devuelve totales por sección y moneda en el servidor.
    - Fijos: 100.000 ARS mensual + 240.000 ARS anual (= 20.000/mes) + 10 USD mensual.
    - Total fijos esperado: {"ARS": 120000.00, "USD": 10.00}.
    """
    u = _crear_usuario(db, "w9")
    fijo1 = SimpleNamespace(
        moneda="ARS", clave="alquiler", transacciones_ids=[],
        monto_mediano_deflactado=Decimal("100000.00"), frecuencia="mensual",
        ultimo_monto=Decimal("100000.00"), fuerza="fuerte", descripcion="Alquiler",
        dia_tipico=5, proxima_fecha=date(2026, 12, 5), ocurrencias=3,
    )
    fijo2 = SimpleNamespace(
        moneda="ARS", clave="seguro", transacciones_ids=[],
        monto_mediano_deflactado=Decimal("240000.00"), frecuencia="anual",
        ultimo_monto=Decimal("240000.00"), fuerza="fuerte", descripcion="Seguro",
        dia_tipico=10, proxima_fecha=date(2027, 1, 10), ocurrencias=2,
    )
    fijo3 = SimpleNamespace(
        moneda="USD", clave="spotify", transacciones_ids=[],
        monto_mediano_deflactado=Decimal("10.00"), frecuencia="mensual",
        ultimo_monto=Decimal("10.00"), fuerza="fuerte", descripcion="Spotify",
        dia_tipico=1, proxima_fecha=date(2026, 12, 1), ocurrencias=3,
    )
    res_cajas = SimpleNamespace(fijos=[fijo1, fijo2, fijo3], costumbre=[], dia_a_dia=[])
    res_hab = SimpleNamespace(fuentes=[], monto=None, tipo="regular")

    monkeypatch.setattr(patrones_service, "hoy_argentina", lambda: HOY_FIJO)
    monkeypatch.setattr(
        patrones_service,
        "cargar_datos_motor",
        lambda *a, **k: {"txs": [], "ipc": {}, "ctx": None},
    )
    monkeypatch.setattr(
        patrones_service, "clasificar_cajas", lambda *a, **k: res_cajas
    )
    monkeypatch.setattr(
        patrones_service, "obtener_ingreso_habitual", lambda *a, **k: res_hab
    )

    resp = patrones_service.armar_lo_que_se_repite(db, u, hoy=HOY_FIJO)
    assert resp.totales["fijos"] == {
        "ARS": Decimal("120000.00"),
        "USD": Decimal("10.00"),
    }
    assert resp.totales["ingresos"] == {}


def test_w10_y_w15_1_totales_metas_y_restante_excedente(db: Session):
    """
    W10 + W15.1:
    - GET /goals/totales devuelve solo monedas con metas activas:
      ARS: objetivo 300k + 200k = 500k, ahorrado 50k + 25k = 75k (pausada excluida).
      USD: sin activas -> no aparece.
    - MetaRead calcula restante y excedente en el servidor.
    """
    u = _crear_usuario(db, "w10")
    m1 = Meta(
        id=uuid4(), usuario_id=u.id, nombre="Auto",
        monto_objetivo=Decimal("300000.00"), monto_actual=Decimal("50000.00"),
        moneda=Moneda.ARS, estado=EstadoMeta.ACTIVA,
    )
    m2 = Meta(
        id=uuid4(), usuario_id=u.id, nombre="PC",
        monto_objetivo=Decimal("200000.00"), monto_actual=Decimal("25000.00"),
        moneda=Moneda.ARS, estado=EstadoMeta.ACTIVA,
    )
    m_paus = Meta(
        id=uuid4(), usuario_id=u.id, nombre="Pausada USD",
        monto_objetivo=Decimal("1000.00"), monto_actual=Decimal("100.00"),
        moneda=Moneda.USD, estado=EstadoMeta.PAUSADA,
    )
    m_exc = Meta(
        id=uuid4(), usuario_id=u.id, nombre="Superada",
        monto_objetivo=Decimal("100.00"), monto_actual=Decimal("135.50"),
        moneda=Moneda.USD, estado=EstadoMeta.COMPLETADA,
    )
    db.add_all([m1, m2, m_paus, m_exc])
    db.commit()

    client, restaurar = _client_para(db, u)
    try:
        r = client.get("/goals/totales")
        assert r.status_code == 200
        assert r.json() == {"ARS": {"objetivo": 500000.0, "ahorrado": 75000.0}}

        m1_read = MetaRead.model_validate(m1)
        assert m1_read.restante == Decimal("250000.00")
        assert m1_read.excedente == Decimal("0.00")

        m_exc_read = MetaRead.model_validate(m_exc)
        assert m_exc_read.restante == Decimal("0.00")
        assert m_exc_read.excedente == Decimal("35.50")
    finally:
        restaurar()
