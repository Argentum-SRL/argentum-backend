"""Tests de la parte P (fase_b2_numeros_bien): resumen superior de Presupuestos."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import sqlite3
import uuid
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import get_current_user
from app.core.catalogo_categorias import ARBOL_CATEGORIAS
from app.core.database import Base, get_db
from app.main import app
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto import (
    EstadoPresupuesto,
    PeriodoPresupuestoTipo,
    Presupuesto,
    RenovacionPresupuesto,
)
from app.models.presupuesto_categoria import PresupuestoCategoria
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import AuthProvider, Moneda, Usuario
from app.services import presupuesto_service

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
    monkeypatch.setattr(presupuesto_service, "hoy_argentina", lambda: HOY_FIJO)
    yield
    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SL = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SL()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _crear_datos_base(db: Session):
    """
    Usa categorías reales del árbol de seeds (ARBOL_CATEGORIAS):
    - C = Alimentación con subcategorías S = Supermercado y S2 = Verdulería
    - D = Ocio
    """
    por_nombre = {c.nombre: c for c in ARBOL_CATEGORIAS}
    assert "Alimentación" in por_nombre
    subs_alim = {s.nombre for s in por_nombre["Alimentación"].subcategorias}
    assert "Supermercado" in subs_alim
    assert "Verdulería" in subs_alim
    assert "Ocio" in por_nombre

    u = Usuario(
        id=uuid4(),
        nombre="Sofía",
        email=f"sofia_p_{uuid4().hex[:8]}@test.com",
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
        tipo_dolar="blue",
    )
    db.add(u)
    db.flush()

    b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("500000.00"),
        saldo_actual=Decimal("500000.00"),
    )
    cat_c = Categoria(
        id=uuid4(), nombre="Alimentación", tipo=TipoCategoria.EGRESO
    )
    cat_d = Categoria(id=uuid4(), nombre="Ocio", tipo=TipoCategoria.EGRESO)
    cat_pago_tc = Categoria(
        id=uuid4(), nombre="Pago de tarjeta", tipo=TipoCategoria.EGRESO
    )
    db.add_all([b, cat_c, cat_d, cat_pago_tc])
    db.flush()

    sub_s = Subcategoria(
        id=uuid4(), categoria_id=cat_c.id, nombre="Supermercado"
    )
    sub_s2 = Subcategoria(
        id=uuid4(), categoria_id=cat_c.id, nombre="Verdulería"
    )
    db.add_all([sub_s, sub_s2])
    db.commit()
    return u, b, cat_c, sub_s, sub_s2, cat_d, cat_pago_tc


def _crear_presupuesto_con_periodo(
    db: Session,
    usuario_id: uuid.UUID,
    nombre: str,
    monto: Decimal,
    moneda: Moneda,
    periodo: PeriodoPresupuestoTipo,
    categoria_id: uuid.UUID | None = None,
    subcategoria_id: uuid.UUID | None = None,
    fecha_inicio: date = date(2026, 11, 1),
    fecha_fin: date = date(2026, 11, 30),
    alertas: list[int] | None = None,
    crear_periodo: bool = True,
) -> Presupuesto:
    p = Presupuesto(
        id=uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        monto=monto,
        moneda=moneda,
        periodo=periodo,
        renovacion=RenovacionPresupuesto.AUTOMATICA,
        estado=EstadoPresupuesto.ACTIVO,
        alertas_porcentajes=alertas if alertas is not None else [80],
    )
    db.add(p)
    db.flush()
    db.add(
        PresupuestoCategoria(
            presupuesto_id=p.id,
            categoria_id=categoria_id,
            subcategoria_id=subcategoria_id,
        )
    )
    if crear_periodo:
        db.add(
            PeriodoPresupuesto(
                id=uuid4(),
                presupuesto_id=p.id,
                fecha_inicio=fecha_inicio,
                fecha_fin=fecha_fin,
                monto_limite=monto,
            )
        )
    db.commit()
    return p


def _gasto(
    db: Session,
    u_id: uuid.UUID,
    b_id: uuid.UUID,
    cat_id: uuid.UUID,
    monto: Decimal,
    sub_id: uuid.UUID | None = None,
    moneda: Moneda = Moneda.ARS,
    fecha: date = HOY_FIJO,
    pago_resumen_vencimiento: date | None = None,
    movimiento_meta_id: uuid.UUID | None = None,
) -> Transaccion:
    tx = Transaccion(
        id=uuid4(),
        usuario_id=u_id,
        billetera_id=b_id,
        categoria_id=cat_id,
        subcategoria_id=sub_id,
        tipo=TipoTransaccion.EGRESO,
        monto=monto,
        moneda=moneda,
        fecha=fecha,
        metodo_pago=MetodoPago.DEBITO,
        origen=OrigenTransaccion.MANUAL,
        descripcion="Gasto P",
        pago_resumen_vencimiento=pago_resumen_vencimiento,
        movimiento_meta_id=movimiento_meta_id,
    )
    db.add(tx)
    db.commit()
    return tx


def _llamar_ruta_resumen(db: Session, u: Usuario):
    prev_db = app.dependency_overrides.get(get_db)
    prev_user = app.dependency_overrides.get(get_current_user)

    def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: u
    try:
        client = TestClient(app)
        return client.get("/presupuestos/resumen")
    finally:
        if prev_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_db
        if prev_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = prev_user


def test_pr1_deduplica_gastos_y_excluye_semanal(db: Session):
    """
    PR.1: Comida mensual 300k (Alimentación), Súper mensual 100k (Supermercado),
    Salidas semanal 50k (Ocio). Gastos: 20k Supermercado, 10k Verdulería, 8k Ocio.

    Cálculo a mano:
    - Mensuales ARS: Comida (300.000) + Súper (100.000) -> cantidad=2, limite=400.000,00.
    - Gasto 20.000 (Supermercado) cae en Comida y Súper -> cuenta UNA vez.
    - Gasto 10.000 (Verdulería) cae en Comida -> total gastado ARS = 30.000,00.
    - Gasto 8.000 (Ocio) es solo semanal -> NO suma en gastado ni limite.
    - porcentaje = 30.000 / 400.000 * 100 = 7.5.
    - en_riesgo: Comida 30k/300k=10% (<80), Súper 20k/100k=20% (<80),
      Salidas 8k/50k=16% (<80) -> en_riesgo = 0.
    """
    u, b, cat_c, sub_s, sub_s2, cat_d, _ = _crear_datos_base(db)
    _crear_presupuesto_con_periodo(
        db, u.id, "Comida", Decimal("300000.00"), Moneda.ARS,
        PeriodoPresupuestoTipo.MENSUAL, categoria_id=cat_c.id,
    )
    _crear_presupuesto_con_periodo(
        db, u.id, "Súper", Decimal("100000.00"), Moneda.ARS,
        PeriodoPresupuestoTipo.MENSUAL, subcategoria_id=sub_s.id,
    )
    _crear_presupuesto_con_periodo(
        db, u.id, "Salidas", Decimal("50000.00"), Moneda.ARS,
        PeriodoPresupuestoTipo.SEMANAL, categoria_id=cat_d.id,
        fecha_inicio=date(2026, 11, 9), fecha_fin=date(2026, 11, 15),
    )

    _gasto(db, u.id, b.id, cat_c.id, Decimal("20000.00"), sub_id=sub_s.id)
    _gasto(db, u.id, b.id, cat_c.id, Decimal("10000.00"), sub_id=sub_s2.id)
    _gasto(db, u.id, b.id, cat_d.id, Decimal("8000.00"))

    resp = _llamar_ruta_resumen(db, u)
    assert resp.status_code == 200
    body = resp.json()
    assert body["cantidad_cobro_a_cobro"] == 2
    assert body["gastado"] == [{"moneda": "ARS", "monto": 30000.0}]
    assert body["limite"] == [{"moneda": "ARS", "monto": 400000.0}]
    assert body["porcentaje"] == 7.5
    assert body["en_riesgo"] == 0


def test_pr2_solo_semanal_devuelve_listas_vacias_y_porcentaje_none(db: Session):
    """PR.2: Solo presupuesto semanal -> cantidad 0, listas vacías y porcentaje None."""
    u, b, _, _, _, cat_d, _ = _crear_datos_base(db)
    _crear_presupuesto_con_periodo(
        db, u.id, "Salidas", Decimal("50000.00"), Moneda.ARS,
        PeriodoPresupuestoTipo.SEMANAL, categoria_id=cat_d.id,
        fecha_inicio=date(2026, 11, 9), fecha_fin=date(2026, 11, 15),
    )
    # Gasto de 45.000 sobre 50.000 = 90% >= 80% -> en_riesgo = 1
    _gasto(db, u.id, b.id, cat_d.id, Decimal("45000.00"))

    resp = _llamar_ruta_resumen(db, u)
    assert resp.status_code == 200
    assert resp.json() == {
        "cantidad_cobro_a_cobro": 0,
        "gastado": [],
        "limite": [],
        "porcentaje": None,
        "en_riesgo": 1,
    }


def test_pr3_presupuesto_usd_convierte_igual_que_uso_periodo(db: Session):
    """PR.3: Presupuesto mensual USD con gasto en ARS convierte igual que uso_periodo."""
    u, b, cat_c, _, _, _, _ = _crear_datos_base(db)
    db.add(
        CotizacionDolar(
            tipo="blue",
            fecha=HOY_FIJO,
            compra=Decimal("1200.00"),
            venta=Decimal("1250.00"),
            promedio=Decimal("1225.00"),
        )
    )
    db.commit()

    p_usd = _crear_presupuesto_con_periodo(
        db, u.id, "Viaje USD", Decimal("200.00"), Moneda.USD,
        PeriodoPresupuestoTipo.MENSUAL, categoria_id=cat_c.id,
    )
    # 24.500 ARS / 1.225 = 20.00 USD exactos
    _gasto(db, u.id, b.id, cat_c.id, Decimal("24500.00"), moneda=Moneda.ARS)

    _, uso = presupuesto_service.uso_actual(db, p_usd, hoy=HOY_FIJO)
    assert uso is not None
    assert Decimal(str(uso.mostrado)) == Decimal("20.00")

    res = presupuesto_service.obtener_resumen_presupuestos(db, u.id, hoy=HOY_FIJO)
    assert res["cantidad_cobro_a_cobro"] == 1
    assert res["gastado"] == [{"moneda": "USD", "monto": Decimal("20.00")}]
    assert res["limite"] == [{"moneda": "USD", "monto": Decimal("200.00")}]
    # Usuario tiene moneda_principal ARS sin presupuestos ARS -> porcentaje None
    assert res["porcentaje"] is None


def test_pr4_excluye_pago_resumen_transferencia_meta_y_tercero(db: Session):
    """PR.4: Pago de resumen, transferencia, aporte a meta y Pasó por mi cuenta no suman."""
    u, b, cat_c, _, _, _, _ = _crear_datos_base(db)
    b2 = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="MP",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
    )
    sub_paso = Subcategoria(
        id=uuid4(), categoria_id=cat_c.id, nombre="Pasó por mi cuenta"
    )
    db.add_all([b2, sub_paso])
    db.commit()

    _crear_presupuesto_con_periodo(
        db, u.id, "Comida", Decimal("100000.00"), Moneda.ARS,
        PeriodoPresupuestoTipo.MENSUAL, categoria_id=cat_c.id,
    )
    # Gasto real que sí suma: 5.000
    _gasto(db, u.id, b.id, cat_c.id, Decimal("5000.00"))
    # Los 4 excluidos por condicion_gasto:
    _gasto(
        db, u.id, b.id, cat_c.id, Decimal("11000.00"),
        pago_resumen_vencimiento=HOY_FIJO,
    )
    _gasto(
        db, u.id, b.id, cat_c.id, Decimal("13000.00"),
        movimiento_meta_id=uuid4(),
    )
    _gasto(
        db, u.id, b.id, cat_c.id, Decimal("14000.00"),
        sub_id=sub_paso.id,
    )
    db.add(
        TransferenciaInterna(
            id=uuid4(),
            usuario_id=u.id,
            billetera_origen_id=b.id,
            billetera_destino_id=b2.id,
            monto=Decimal("12000.00"),
            moneda=Moneda.ARS,
            monto_origen=Decimal("12000.00"),
            moneda_origen=Moneda.ARS,
            monto_destino=Decimal("12000.00"),
            moneda_destino=Moneda.ARS,
            fecha=HOY_FIJO,
        )
    )
    db.commit()

    res = presupuesto_service.obtener_resumen_presupuestos(db, u.id, hoy=HOY_FIJO)
    assert res["gastado"] == [{"moneda": "ARS", "monto": Decimal("5000.00")}]
    assert res["porcentaje"] == Decimal("5.0")


def test_pr5_ruta_resumen_no_crea_periodos(db: Session):
    """PR.5: GET /presupuestos/resumen es solo lectura y no inserta ningún período."""
    u, _, cat_c, _, _, _, _ = _crear_datos_base(db)
    _crear_presupuesto_con_periodo(
        db, u.id, "Sin periodo", Decimal("100000.00"), Moneda.ARS,
        PeriodoPresupuestoTipo.MENSUAL, categoria_id=cat_c.id,
        crear_periodo=False,
    )
    antes = db.execute(select(func.count(PeriodoPresupuesto.id))).scalar_one()
    assert antes == 0

    resp = _llamar_ruta_resumen(db, u)
    assert resp.status_code == 200
    assert resp.json()["cantidad_cobro_a_cobro"] == 0

    despues = db.execute(select(func.count(PeriodoPresupuesto.id))).scalar_one()
    assert despues == antes == 0
