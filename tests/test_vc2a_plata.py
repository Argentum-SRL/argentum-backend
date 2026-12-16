"""Pruebas de reglas centrales y cálculos de plata para gastar (fase_vc2a_plata_para_gastar)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.database import Base
from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    PropositoApartado,
    TipoCuenta,
)
from app.models.contenedor import Contenedor
from app.models.cotizacion_dolar import CotizacionDolar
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
from app.schemas.tools import CanAffordAhorrosData
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    ajuste_saldo_service,
    aviso_fin_de_mes_service,
    consejos_extra_datos,
    contexto_financiero_service,
    contrato_numero_service,
    dashboard_service,
    fin_de_mes_service,
    pagos_proximos_service,
    perfil_financiero_service,
    permitirse_service,
    transferencia_service,
)
from app.services.definiciones_service import (
    cond_apartado_de_ahorro,
    cond_billetera_inversion,
    cond_billetera_operativa,
    cond_cuenta_automatica,
    cond_plata_para_gastar,
    condicion_gasto,
    condicion_ingreso,
    es_apartado_de_ahorro,
    es_billetera_de_inversion,
    es_cuenta_automatica,
    es_plata_para_gastar,
    ids_billeteras_inversion,
)
from app.utils.fecha import TZ_ARGENTINA
from tests.reloj import fijar_hoy

HOY_TEST = date(2026, 11, 15)
FECHA_SALDO_BASE = date(2026, 10, 1)
CREACION_BASE = datetime(2026, 10, 1, 12, 0, tzinfo=TZ_ARGENTINA)


@dataclass
class PersonaA:
    """Agrupa usuario, cuentas y contenedores de la fixture común PERSONA_A."""

    usuario: Usuario
    g1: Billetera
    g2: Billetera
    g3: Billetera
    g4: Billetera
    g5: Billetera
    b1: Billetera
    ef_ars: Billetera
    ef_usd: Billetera
    contenedor_galicia: Contenedor
    contenedor_balanz: Contenedor

    @property
    def todas(self) -> list[Billetera]:
        return [
            self.g1,
            self.g2,
            self.g3,
            self.g4,
            self.g5,
            self.b1,
            self.ef_ars,
            self.ef_usd,
        ]


@pytest.fixture(autouse=True)
def _sqlite_compat(monkeypatch):
    """Registra compatibilidad de JSONB y UUID para SQLite en memoria."""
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
    fijar_hoy(monkeypatch, HOY_TEST)

    yield

    if not had_sqlite:
        specs = getattr(
            getattr(JSONB, "_compiler_dispatcher", None), "specs", None
        )
        if isinstance(specs, dict):
            specs.pop("sqlite", None)


@pytest.fixture
def db() -> Session:
    """Crea una sesión SQLite en memoria con todo el esquema ORM."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def crear_persona_a(
    db: Session,
    hoy: date = HOY_TEST,
    con_apartados: bool = True,
) -> PersonaA:
    """Arma PERSONA_A en la sesión dada con sus 8 cuentas (o 5 sin apartados)."""
    usuario = Usuario(
        id=uuid.uuid4(),
        email=f"vc2a_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Persona A",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        moneda_secundaria_activa=True,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=CREACION_BASE,
    )
    db.add(usuario)
    db.flush()

    cot = db.execute(
        select(CotizacionDolar).where(
            CotizacionDolar.tipo == "oficial",
            CotizacionDolar.fecha == hoy,
        )
    ).scalar_one_or_none()
    if cot is None:
        db.add(
            CotizacionDolar(
                fecha=hoy,
                tipo="oficial",
                compra=Decimal("1000.00"),
                venta=Decimal("1000.00"),
                promedio=Decimal("1000.00"),
            )
        )

    def _cta(
        nombre: str,
        moneda: Moneda,
        saldo: str,
        *,
        entidad_id: str | None = None,
        tipo_cuenta: TipoCuenta = TipoCuenta.DIA_A_DIA,
        proposito: PropositoApartado | None = None,
        es_principal: bool = False,
        es_efectivo: bool = False,
        es_inversion: bool = False,
    ) -> Billetera:
        val = Decimal(saldo)
        b = Billetera(
            id=uuid.uuid4(),
            usuario_id=usuario.id,
            nombre=nombre,
            moneda=moneda,
            saldo_inicial=val,
            saldo_actual=val,
            fecha_saldo=FECHA_SALDO_BASE,
            tiene_punto_partida=True,
            estado=EstadoBilletera.ACTIVA,
            entidad_id=entidad_id,
            tipo_cuenta=tipo_cuenta,
            proposito_apartado=proposito,
            es_principal=es_principal,
            es_efectivo=es_efectivo,
            es_inversion=es_inversion,
            fecha_creacion=CREACION_BASE,
        )
        db.add(b)
        db.flush()
        return b

    g1 = _cta(
        "Galicia",
        Moneda.ARS,
        "100000.00",
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        es_principal=True,
    )
    g2 = None
    g3 = None
    if con_apartados:
        g2 = _cta(
            "Vacaciones",
            Moneda.ARS,
            "50000.00",
            entidad_id="galicia",
            tipo_cuenta=TipoCuenta.APARTADO,
            proposito=PropositoApartado.AHORRO,
        )
        g3 = _cta(
            "Para el alquiler",
            Moneda.ARS,
            "30000.00",
            entidad_id="galicia",
            tipo_cuenta=TipoCuenta.APARTADO,
            proposito=PropositoApartado.GASTOS_MES,
        )
    g4 = _cta(
        "Galicia USD",
        Moneda.USD,
        "200.00",
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
    )
    g5 = None
    if con_apartados:
        g5 = _cta(
            "Ahorro en dólares",
            Moneda.USD,
            "100.00",
            entidad_id="galicia",
            tipo_cuenta=TipoCuenta.APARTADO,
            proposito=PropositoApartado.AHORRO,
        )
    b1 = _cta(
        "Balanz",
        Moneda.ARS,
        "400000.00",
        entidad_id="balanz",
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
    )
    ef_ars = _cta(
        "Efectivo Pesos",
        Moneda.ARS,
        "10000.00",
        es_efectivo=True,
    )
    ef_usd = _cta(
        "Efectivo Dólares",
        Moneda.USD,
        "0.00",
        es_efectivo=True,
    )
    db.commit()

    cuentas_ref = [c for c in (g1, g2, g3, g4, g5, b1, ef_ars, ef_usd) if c is not None]
    for c in cuentas_ref:
        db.refresh(c)

    cont_gal = db.get(Contenedor, g1.contenedor_id)
    cont_bal = db.get(Contenedor, b1.contenedor_id)
    assert cont_gal is not None and cont_gal.nombre == "Galicia"
    assert cont_bal is not None

    # Control de contenedor único Galicia y principal_de_moneda
    for c in [x for x in (g1, g2, g3, g4, g5) if x is not None]:
        assert c.contenedor_id == cont_gal.id
    assert g1.principal_de_moneda is True
    assert g4.principal_de_moneda is True
    if con_apartados:
        assert g2.principal_de_moneda is False
        assert g3.principal_de_moneda is False
        assert g5.principal_de_moneda is False

    return PersonaA(
        usuario=usuario,
        g1=g1,
        g2=g2,
        g3=g3,
        g4=g4,
        g5=g5,
        b1=b1,
        ef_ars=ef_ars,
        ef_usd=ef_usd,
        contenedor_galicia=cont_gal,
        contenedor_balanz=cont_bal,
    )


@pytest.fixture
def persona_a(db: Session) -> PersonaA:
    """Fixture común PERSONA_A."""
    return crear_persona_a(db)


# ==============================================================================
# PARTE R — REGLAS CENTRALES (R.1, R.2, R.3)
# ==============================================================================


def test_r1_reglas_sueltas_en_memoria():
    """R.1: tabla 6x4 de reglas en memoria (con tipo_cuenta y respaldo sin tipo_cuenta)."""
    # (objeto, es_inv, es_apartado_ahorro, es_plata_gastar, es_auto)
    casos = [
        (
            SimpleNamespace(tipo_cuenta="dia_a_dia", proposito_apartado=None),
            False,
            False,
            True,
            True,
        ),
        (
            SimpleNamespace(
                tipo_cuenta="apartado", proposito_apartado="ahorro"
            ),
            False,
            True,
            False,
            False,
        ),
        (
            SimpleNamespace(
                tipo_cuenta="apartado", proposito_apartado="gastos_mes"
            ),
            False,
            False,
            True,
            False,
        ),
        (
            # Caso clave: tipo_cuenta manda sobre es_inversion
            SimpleNamespace(
                tipo_cuenta="inversion",
                proposito_apartado=None,
                es_inversion=False,
            ),
            True,
            False,
            False,
            False,
        ),
        (
            SimpleNamespace(es_inversion=True),
            True,
            False,
            False,
            False,
        ),
        (
            SimpleNamespace(es_inversion=False),
            False,
            False,
            True,
            True,
        ),
    ]

    for obj, exp_inv, exp_ap, exp_gastar, exp_auto in casos:
        assert es_billetera_de_inversion(obj) is exp_inv
        assert es_apartado_de_ahorro(obj) is exp_ap
        assert es_plata_para_gastar(obj) is exp_gastar
        assert es_cuenta_automatica(obj) is exp_auto

    assert es_billetera_de_inversion(None) is False
    assert es_apartado_de_ahorro(None) is False
    assert es_plata_para_gastar(None) is False
    assert es_cuenta_automatica(None) is False


def test_r2_condiciones_sql_sobre_persona_a(db: Session, persona_a: PersonaA):
    """R.2: condiciones SQL de definiciones_service filtran exactamente las cuentas esperadas."""
    uid = persona_a.usuario.id

    def _ids(cond) -> set[uuid.UUID]:
        return set(
            db.execute(
                select(Billetera.id).where(Billetera.usuario_id == uid, cond)
            )
            .scalars()
            .all()
        )

    assert _ids(cond_plata_para_gastar()) == {
        persona_a.g1.id,
        persona_a.g3.id,
        persona_a.g4.id,
        persona_a.ef_ars.id,
        persona_a.ef_usd.id,
    }
    assert _ids(cond_apartado_de_ahorro()) == {
        persona_a.g2.id,
        persona_a.g5.id,
    }
    assert _ids(cond_billetera_inversion()) == {persona_a.b1.id}
    assert _ids(cond_billetera_operativa()) == {
        persona_a.g1.id,
        persona_a.g2.id,
        persona_a.g3.id,
        persona_a.g4.id,
        persona_a.g5.id,
        persona_a.ef_ars.id,
        persona_a.ef_usd.id,
    }
    assert _ids(cond_cuenta_automatica()) == {
        persona_a.g1.id,
        persona_a.g4.id,
        persona_a.ef_ars.id,
        persona_a.ef_usd.id,
    }
    assert ids_billeteras_inversion(db, uid) == {persona_a.b1.id}


def test_r3_condicion_gasto_y_ingreso_con_apartados(
    db: Session, persona_a: PersonaA
):
    """R.3: los movimientos de apartados cuentan como gasto/ingreso; los de inversión no."""
    uid = persona_a.usuario.id

    def _tx(billetera: Billetera, tipo: TipoTransaccion, monto: str) -> None:
        db.add(
            Transaccion(
                id=uuid.uuid4(),
                usuario_id=uid,
                billetera_id=billetera.id,
                tipo=tipo,
                monto=Decimal(monto),
                moneda=Moneda.ARS,
                fecha=HOY_TEST,
                descripcion="Movimiento prueba",
                metodo_pago=MetodoPago.DEBITO,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            )
        )

    _tx(persona_a.g2, TipoTransaccion.EGRESO, "5000.00")
    _tx(persona_a.g3, TipoTransaccion.EGRESO, "3000.00")
    _tx(persona_a.b1, TipoTransaccion.EGRESO, "7000.00")
    _tx(persona_a.g2, TipoTransaccion.INGRESO, "1000.00")
    db.commit()

    total_gastos = db.execute(
        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
            condicion_gasto(uid, desde=HOY_TEST, hasta=HOY_TEST, hoy=HOY_TEST)
        )
    ).scalar()
    total_ingresos = db.execute(
        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
            condicion_ingreso(
                uid, desde=HOY_TEST, hasta=HOY_TEST, hoy=HOY_TEST
            )
        )
    ).scalar()

    assert Decimal(str(total_gastos)) == Decimal("8000.00")
    assert Decimal(str(total_ingresos)) == Decimal("1000.00")


# ==============================================================================
# PARTE U — CÁLCULOS (U.1 a U.10)
# ==============================================================================


def test_u1_disponible_libre_excluye_apartado_ahorro(
    db: Session, persona_a: PersonaA
):
    """U.1: disponible libre suma G1 + G3 + efectivo en ARS (140.000) y G4 en USD (200)."""
    fin_ciclo = date(2026, 11, 30)
    disp = pagos_proximos_service.calcular_disponible_libre(
        db=db,
        usuario=persona_a.usuario,
        fecha_fin_ciclo=fin_ciclo,
        hoy=HOY_TEST,
    )
    assert disp["ars"]["saldo_total"] == Decimal("140000.00")
    assert disp["ars"]["saldo_disponible"] == Decimal("140000.00")
    assert disp["usd"]["saldo_total"] == Decimal("200.00")
    assert disp["usd"]["saldo_disponible"] == Decimal("200.00")


def test_u2_dashboard_resumen_completo_y_billeteras_data(
    db: Session, persona_a: PersonaA, monkeypatch
):
    """U.2: dashboard suma solo plata para gastar (140.000 ARS / 200 USD) y lista las 8."""
    monkeypatch.setattr(
        dashboard_service,
        "get_cotizacion_usuario",
        lambda _u: {"tipo": "oficial", "compra": 1000.0, "venta": 1000.0},
    )
    res = dashboard_service.get_resumen_completo(db, persona_a.usuario)
    disp = res["saldo_disponible"]
    assert disp["ars"]["saldo_total"] == Decimal("140000.00")
    assert disp["usd"]["saldo_total"] == Decimal("200.00")
    assert res["resumen"]["disponible_real"]["ars"]["saldo_billeteras"] == 140000.0
    assert res["resumen"]["disponible_real"]["usd"]["saldo_billeteras"] == 200.0
    assert len(res["billeteras"]) == 8


def test_u3_contexto_financiero_wallets_override(
    db: Session, persona_a: PersonaA
):
    """U.3: contexto_financiero con wallets_override de las 8 cuentas da igual que U.1."""
    res = contexto_financiero_service._calcular_saldo_disponible_sync(
        db=db,
        usuario_id=persona_a.usuario.id,
        wallets_override=persona_a.todas,
    )
    assert res["ars"]["total_billeteras"] == Decimal("140000.00")
    assert res["ars"]["saldo_disponible"] == Decimal("140000.00")
    assert res["usd"]["total_billeteras"] == Decimal("200.00")
    assert res["usd"]["saldo_disponible"] == Decimal("200.00")


def test_u4_fin_de_mes_y_transferencias_a_apartados(
    db: Session, persona_a: PersonaA
):
    """U.4: pasar plata a un apartado de ahorro baja saldo_hoy sin alterar saldo_inicio.

    D-AP (09/12/2026): G3 no tuvo gastos en los últimos 2 meses, así que al guardar el pase
    la app deduce que es para ahorrar y deja de contar como plata para gastar: saldo_hoy baja
    sus 30.000 más los 10.000 del pase y saldo_inicio baja sus 30.000.
    """
    fdm0 = fin_de_mes_service.calcular_fin_de_mes(
        db, persona_a.usuario, hoy=HOY_TEST
    )
    assert fdm0.saldo_hoy == Decimal("140000.00")
    saldo_inicio_antes = fdm0.saldo_inicio

    # Transferencia de 20.000 de G1 a G2 (apartado ahorro)
    transferencia_service.crear_transferencia(
        db,
        persona_a.usuario.id,
        TransferenciaInternaCreate(
            billetera_origen_id=persona_a.g1.id,
            billetera_destino_id=persona_a.g2.id,
            monto=Decimal("20000.00"),
            moneda=Moneda.ARS,
            fecha=HOY_TEST,
        ),
    )
    fdm1 = fin_de_mes_service.calcular_fin_de_mes(
        db, persona_a.usuario, hoy=HOY_TEST
    )
    assert fdm1.saldo_hoy == Decimal("120000.00")
    assert fdm1.saldo_inicio == saldo_inicio_antes

    # Transferencia de 10.000 de G1 a G3 (apartado gastos_mes)
    transferencia_service.crear_transferencia(
        db,
        persona_a.usuario.id,
        TransferenciaInternaCreate(
            billetera_origen_id=persona_a.g1.id,
            billetera_destino_id=persona_a.g3.id,
            monto=Decimal("10000.00"),
            moneda=Moneda.ARS,
            fecha=HOY_TEST,
        ),
    )
    fdm2 = fin_de_mes_service.calcular_fin_de_mes(
        db, persona_a.usuario, hoy=HOY_TEST
    )
    assert fdm2.saldo_hoy == Decimal("80000.00")
    assert fdm2.saldo_inicio == saldo_inicio_antes - Decimal("30000.00")
    db.refresh(persona_a.g3)
    assert persona_a.g3.proposito_apartado == PropositoApartado.AHORRO


def test_u5_monedas_con_saldo_apartados(db: Session):
    """U.5: apartado ahorro USD no habilita USD en monedas_con_saldo; gastos_mes USD sí."""
    usuario_b = Usuario(
        id=uuid.uuid4(),
        email=f"vc2a_b_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Persona B",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        moneda_secundaria_activa=True,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=CREACION_BASE,
    )
    db.add(usuario_b)
    db.flush()

    db.add(
        Billetera(
            id=uuid.uuid4(),
            usuario_id=usuario_b.id,
            nombre="Ahorro USD",
            moneda=Moneda.USD,
            saldo_inicial=Decimal("100.00"),
            saldo_actual=Decimal("100.00"),
            fecha_saldo=FECHA_SALDO_BASE,
            tiene_punto_partida=True,
            estado=EstadoBilletera.ACTIVA,
            entidad_id="galicia",
            tipo_cuenta=TipoCuenta.APARTADO,
            proposito_apartado=PropositoApartado.AHORRO,
            fecha_creacion=CREACION_BASE,
        )
    )
    db.add(
        Billetera(
            id=uuid.uuid4(),
            usuario_id=usuario_b.id,
            nombre="Efectivo Pesos",
            moneda=Moneda.ARS,
            saldo_inicial=Decimal("5000.00"),
            saldo_actual=Decimal("5000.00"),
            fecha_saldo=FECHA_SALDO_BASE,
            tiene_punto_partida=True,
            estado=EstadoBilletera.ACTIVA,
            es_efectivo=True,
            tipo_cuenta=TipoCuenta.DIA_A_DIA,
            fecha_creacion=CREACION_BASE,
        )
    )
    db.commit()

    assert aviso_fin_de_mes_service.monedas_con_saldo(
        db, usuario_b.id
    ) == frozenset({"ARS"})

    # Sumar apartado gastos_mes en USD con punto de partida
    db.add(
        Billetera(
            id=uuid.uuid4(),
            usuario_id=usuario_b.id,
            nombre="Gastos USD",
            moneda=Moneda.USD,
            saldo_inicial=Decimal("50.00"),
            saldo_actual=Decimal("50.00"),
            fecha_saldo=FECHA_SALDO_BASE,
            tiene_punto_partida=True,
            estado=EstadoBilletera.ACTIVA,
            entidad_id="galicia",
            tipo_cuenta=TipoCuenta.APARTADO,
            proposito_apartado=PropositoApartado.GASTOS_MES,
            fecha_creacion=CREACION_BASE,
        )
    )
    db.commit()

    assert aviso_fin_de_mes_service.monedas_con_saldo(
        db, usuario_b.id
    ) == frozenset({"ARS", "USD"})


def test_u6_cobertura_usuario_excluye_apartado_ahorro(
    db: Session, persona_a: PersonaA, monkeypatch
):
    """U.6: cobertura_usuario mide solo cuentas con plata para gastar y excluye G2."""
    medidas: set[uuid.UUID] = set()
    mapa_cob = {
        persona_a.g1.id: {"mostrar": True, "por_cada_100": 95},
        persona_a.g2.id: {"mostrar": True, "por_cada_100": 40},
        persona_a.g3.id: {"mostrar": True, "por_cada_100": 90},
    }

    def _fake_cob(_db, billetera_id, hoy=None):
        medidas.add(billetera_id)
        return mapa_cob.get(billetera_id, {"mostrar": False, "por_cada_100": None})

    monkeypatch.setattr(ajuste_saldo_service, "calcular_cobertura", _fake_cob)

    cob = contrato_numero_service.cobertura_usuario(
        db, persona_a.usuario.id, HOY_TEST
    )
    assert cob == 90
    assert medidas == {
        persona_a.g1.id,
        persona_a.g3.id,
        persona_a.g4.id,
        persona_a.ef_ars.id,
        persona_a.ef_usd.id,
    }


def test_u7_consejos_extra_usd_propios(db: Session, persona_a: PersonaA):
    """U.7: recolectar_extra cuenta solo USD de plata para gastar (200 de G4, no G5)."""
    datos = consejos_extra_datos.recolectar_extra(
        db=db,
        usuario=persona_a.usuario,
        hoy=HOY_TEST,
        cerrados=[],
        ciclo_actual=(date(2026, 11, 1), date(2026, 11, 30)),
    )
    assert datos.usd_propios == Decimal("200.00")


def test_u8_permitirse_recolectar_y_bloque_ahorros(
    db: Session, persona_a: PersonaA
):
    """U.8: recolectar suma apartados de ahorro (150.000) y resolver_consulta los expone."""
    datos = permitirse_service.recolectar(db, persona_a.usuario, hoy=HOY_TEST)
    assert datos.inversiones == Decimal("400000.00")
    assert datos.apartados == Decimal("150000.00")
    assert datos.dolares_en_pesos == Decimal("200000.00")
    assert datos.metas == Decimal("0.00")
    assert datos.ahorros_total == Decimal("750000.00")
    assert datos.libre == Decimal("140000.00")

    resp = permitirse_service.resolver_consulta(
        db=db,
        usuario=persona_a.usuario,
        datos=datos,
        precio_total=Decimal("300000.00"),
        modo="contado",
        hoy=HOY_TEST,
    )
    assert resp["resultado"] == "ahorros"
    esperado_ahorros = {
        "inversiones": 400000.0,
        "dolares_usd": 200.0,
        "dolares_en_pesos": 200000.0,
        "metas": 0.0,
        "apartados": 150000.0,
        "total": 750000.0,
    }
    assert resp["ahorros"] == esperado_ahorros
    esquema = CanAffordAhorrosData(**resp["ahorros"])
    assert esquema.apartados == 150000.0
    assert esquema.total == 750000.0


def test_u9_te_bancas_incluye_apartados(db: Session, persona_a: PersonaA):
    """U.9: perfil_financiero_service._recolectar_bancas mantiene apartados dentro de plata."""
    _fila, info = perfil_financiero_service._recolectar_bancas(
        db=db,
        usuario=persona_a.usuario,
        hoy_ref=HOY_TEST,
        moneda="ARS",
        compra_hoy=Decimal("1000.00"),
        venta_hoy=Decimal("1000.00"),
        gastos_serie=[Decimal("100000.00")],
        cobertura=None,
        datos_viejos=False,
    )
    assert info["plata"] == Decimal("490000.00")
    assert info["invertido"] == Decimal("400000.00")


def test_u10_sin_apartados_nada_cambia(db: Session):
    """U.10: PERSONA_A sin G2, G3 ni G5 conserva todos los números originales intactos."""
    pa = crear_persona_a(db, con_apartados=False)
    disp = pagos_proximos_service.calcular_disponible_libre(
        db=db,
        usuario=pa.usuario,
        fecha_fin_ciclo=date(2026, 11, 30),
        hoy=HOY_TEST,
    )
    assert disp["ars"]["saldo_disponible"] == Decimal("110000.00")
    assert disp["usd"]["saldo_disponible"] == Decimal("200.00")

    datos = permitirse_service.recolectar(db, pa.usuario, hoy=HOY_TEST)
    assert datos.apartados == Decimal("0.00")
    assert datos.ahorros_total == Decimal("600000.00")
    resp = permitirse_service.resolver_consulta(
        db=db,
        usuario=pa.usuario,
        datos=datos,
        precio_total=Decimal("200000.00"),
        modo="contado",
        hoy=HOY_TEST,
    )
    assert resp["resultado"] == "ahorros"
    assert resp["ahorros"]["apartados"] == 0.0
    assert resp["ahorros"]["total"] == 600000.0

    _fila, info = perfil_financiero_service._recolectar_bancas(
        db=db,
        usuario=pa.usuario,
        hoy_ref=HOY_TEST,
        moneda="ARS",
        compra_hoy=Decimal("1000.00"),
        venta_hoy=Decimal("1000.00"),
        gastos_serie=[Decimal("100000.00")],
        cobertura=None,
        datos_viejos=False,
    )
    assert info["plata"] == Decimal("310000.00")
