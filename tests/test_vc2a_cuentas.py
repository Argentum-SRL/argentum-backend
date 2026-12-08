"""Pruebas de elección automática de cuenta y prohibición de pago desde inversión (Parte C)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import sqlite3
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine, text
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
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.subcategoria import EstadoSubcategoria, Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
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
from app.services import cuentas_service, cuotas_service, pago_resumen_service
from tests.reloj import fijar_hoy
from tests.test_vc2a_plata import (
    CREACION_BASE,
    FECHA_SALDO_BASE,
    HOY_TEST,
    PersonaA,
    crear_persona_a,
)

VENCIMIENTO_RESUMEN = date(2026, 11, 20)
ERR_NO_ADMITE = "Esta billetera no admite pagos de tarjeta ni cuotas."
ERR_SIN_USD = (
    "No tenés una billetera en dólares. "
    "Podés pagar en pesos los consumos en dólares."
)
ERR_ELEGI_USD = "Elegí de qué cuenta en dólares pagás."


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


@pytest.fixture
def persona_a(db: Session) -> PersonaA:
    """Fixture común PERSONA_A."""
    return crear_persona_a(db)


def _asegurar_categoria_banco(db: Session) -> None:
    """Crea categoría Banco y subcategoría Tarjeta de crédito en SQLite si faltan."""
    cat = db.query(Categoria).filter(Categoria.nombre == "Banco").first()
    if cat is None:
        cat = Categoria(
            id=uuid.uuid4(),
            nombre="Banco",
            tipo=TipoCategoria.EGRESO,
            estado=EstadoCategoria.ACTIVA,
        )
        db.add(cat)
        db.flush()
    sub = (
        db.query(Subcategoria)
        .filter(
            Subcategoria.categoria_id == cat.id,
            Subcategoria.nombre == "Tarjeta de crédito",
        )
        .first()
    )
    if sub is None:
        db.add(
            Subcategoria(
                id=uuid.uuid4(),
                categoria_id=cat.id,
                nombre="Tarjeta de crédito",
                estado=EstadoSubcategoria.ACTIVA,
                es_sistema=True,
            )
        )
        db.flush()


def _crear_tarjeta_con_cuota(
    db: Session,
    usuario_id: uuid.UUID,
    billetera_base_id: uuid.UUID,
    moneda_cuota: Moneda,
    monto_cuota: Decimal,
    vencimiento: date = VENCIMIENTO_RESUMEN,
) -> tuple[TarjetaCredito, GrupoCuotas]:
    """Crea una tarjeta activa con un grupo de 1 cuota impaga para el resumen indicado."""
    _asegurar_categoria_banco(db)
    tarjeta = TarjetaCredito(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        billetera_id=billetera_base_id,
        nombre="Visa 1234",
        red=RedTarjeta.VISA,
        dia_cierre=10,
        dia_vencimiento=20,
        moneda=Moneda.ARS,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(tarjeta)
    db.flush()

    tx_padre = Transaccion(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        billetera_id=billetera_base_id,
        tarjeta_id=tarjeta.id,
        tipo=TipoTransaccion.EGRESO,
        monto=monto_cuota,
        moneda=moneda_cuota,
        fecha=date(2026, 11, 5),
        descripcion="Compra prueba",
        metodo_pago=MetodoPago.CREDITO,
        es_padre_cuotas=True,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    db.add(tx_padre)
    db.flush()

    grupo = GrupoCuotas(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        tarjeta_id=tarjeta.id,
        transaccion_padre_id=tx_padre.id,
        descripcion="Compra prueba",
        monto_total=monto_cuota,
        total_financiado=monto_cuota,
        cantidad_cuotas=1,
        moneda=moneda_cuota,
        estado=EstadoGrupoCuotas.ACTIVO,
        primer_vencimiento=vencimiento,
    )
    db.add(grupo)
    db.flush()

    tx_hija = Transaccion(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        billetera_id=billetera_base_id,
        tarjeta_id=tarjeta.id,
        grupo_cuotas_id=grupo.id,
        tipo=TipoTransaccion.EGRESO,
        monto=monto_cuota,
        moneda=moneda_cuota,
        fecha=vencimiento,
        descripcion="Compra prueba (Cuota 1/1)",
        metodo_pago=MetodoPago.CREDITO,
        es_cuota_hija=True,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
    )
    db.add(tx_hija)
    db.flush()

    cuota = Cuota(
        id=uuid.uuid4(),
        grupo_id=grupo.id,
        transaccion_id=tx_hija.id,
        numero_cuota=1,
        monto_proyectado=monto_cuota,
        fecha_vencimiento=vencimiento,
        pagada=False,
    )
    db.add(cuota)
    db.commit()
    return tarjeta, grupo


# ==============================================================================
# PARTE C — ELEGIR CUENTA Y QUIÉN NO PAGA (C.1 a C.5)
# ==============================================================================


def test_c1_cuenta_para_movimiento_casos_basicos(
    db: Session, persona_a: PersonaA
):
    """C.1: devuelve principal automática por moneda, None para inversión y LookupError ajeno."""
    uid = persona_a.usuario.id
    cont_gal = persona_a.contenedor_galicia.id
    cont_bal = persona_a.contenedor_balanz.id

    cta_ars = cuentas_service.cuenta_para_movimiento(db, uid, cont_gal, "ARS")
    assert cta_ars is not None and cta_ars.id == persona_a.g1.id

    cta_usd = cuentas_service.cuenta_para_movimiento(db, uid, cont_gal, "USD")
    assert cta_usd is not None and cta_usd.id == persona_a.g4.id

    cta_usd_enum = cuentas_service.cuenta_para_movimiento(
        db, uid, cont_gal, Moneda.USD
    )
    assert cta_usd_enum is not None and cta_usd_enum.id == persona_a.g4.id

    assert cuentas_service.cuenta_para_movimiento(db, uid, cont_bal, "ARS") is None

    otra = Usuario(
        id=uuid.uuid4(),
        email=f"vc2a_otra_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Otra Persona",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=CREACION_BASE,
    )
    db.add(otra)
    db.commit()

    with pytest.raises(LookupError) as exc:
        cuentas_service.cuenta_para_movimiento(db, otra.id, cont_gal, "ARS")
    assert str(exc.value) == "No se encontró esa billetera."


def test_c2_cuenta_para_movimiento_nunca_elige_apartado(
    db: Session, persona_a: PersonaA
):
    """C.2: al archivar G1 o tener solo un apartado gastos_mes, devuelve None."""
    uid = persona_a.usuario.id
    cont_gal = persona_a.contenedor_galicia.id

    persona_a.g1.estado = EstadoBilletera.ARCHIVADA
    db.commit()
    db.refresh(persona_a.g2)
    db.refresh(persona_a.g3)
    assert persona_a.g2.principal_de_moneda is False
    assert persona_a.g3.principal_de_moneda is False
    assert cuentas_service.cuenta_para_movimiento(db, uid, cont_gal, "ARS") is None

    # Persona con contenedor "Naranja X" que solo tiene un apartado gastos_mes en pesos
    u_nx = Usuario(
        id=uuid.uuid4(),
        email=f"vc2a_nx_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Usuario NX",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=CREACION_BASE,
    )
    db.add(u_nx)
    db.flush()

    ap_nx = Billetera(
        id=uuid.uuid4(),
        usuario_id=u_nx.id,
        nombre="Naranja X",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("25000.00"),
        saldo_actual=Decimal("25000.00"),
        fecha_saldo=FECHA_SALDO_BASE,
        tiene_punto_partida=True,
        estado=EstadoBilletera.ACTIVA,
        entidad_id="naranja_x",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.GASTOS_MES,
        fecha_creacion=CREACION_BASE,
    )
    db.add(ap_nx)
    db.commit()
    db.refresh(ap_nx)

    assert (
        cuentas_service.cuenta_para_movimiento(
            db, u_nx.id, ap_nx.contenedor_id, "ARS"
        )
        is None
    )

    # Guardia defensiva: incluso si principal_de_moneda quedara en true en BD,
    # cuenta_para_movimiento exige cond_cuenta_automatica y devuelve None.
    db.execute(
        text(
            "UPDATE billeteras SET principal_de_moneda = 1 WHERE id = :bid"
        ),
        {"bid": ap_nx.id.hex},
    )
    db.commit()
    assert (
        cuentas_service.cuenta_para_movimiento(
            db, u_nx.id, ap_nx.contenedor_id, "ARS"
        )
        is None
    )


def test_c3_pago_resumen_usd_automatico_ignora_apartados(db: Session):
    """C.3: pago en USD sin billetera elegida ignora apartados y usa la cuenta día a día."""
    usuario = Usuario(
        id=uuid.uuid4(),
        email=f"vc2a_c3_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Usuario C3",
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

    cta_ars = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        fecha_saldo=FECHA_SALDO_BASE,
        tiene_punto_partida=True,
        estado=EstadoBilletera.ACTIVA,
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        es_principal=True,
        fecha_creacion=CREACION_BASE,
    )
    ap_usd = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        nombre="Ahorro USD",
        moneda=Moneda.USD,
        saldo_inicial=Decimal("150.00"),
        saldo_actual=Decimal("150.00"),
        fecha_saldo=FECHA_SALDO_BASE,
        tiene_punto_partida=True,
        estado=EstadoBilletera.ACTIVA,
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=CREACION_BASE,
    )
    db.add_all([cta_ars, ap_usd])
    db.commit()

    tarjeta, _grupo = _crear_tarjeta_con_cuota(
        db, usuario.id, cta_ars.id, Moneda.USD, Decimal("50.00")
    )

    with pytest.raises(HTTPException) as exc:
        pago_resumen_service.pagar_resumen_tarjeta(
            db=db,
            usuario_id=usuario.id,
            tarjeta_id=tarjeta.id,
            fecha_pago=HOY_TEST,
            fecha_resumen=VENCIMIENTO_RESUMEN,
            moneda=Moneda.USD,
            billetera_id=None,
            pesificar=False,
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == ERR_ELEGI_USD

    # Al sumar una cuenta día a día en dólares, paga desde esa y no toca el apartado
    dia_usd = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        nombre="Galicia USD",
        moneda=Moneda.USD,
        saldo_inicial=Decimal("200.00"),
        saldo_actual=Decimal("200.00"),
        fecha_saldo=FECHA_SALDO_BASE,
        tiene_punto_partida=True,
        estado=EstadoBilletera.ACTIVA,
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=CREACION_BASE,
    )
    db.add(dia_usd)
    db.commit()

    tx = pago_resumen_service.pagar_resumen_tarjeta(
        db=db,
        usuario_id=usuario.id,
        tarjeta_id=tarjeta.id,
        fecha_pago=HOY_TEST,
        fecha_resumen=VENCIMIENTO_RESUMEN,
        moneda=Moneda.USD,
        billetera_id=None,
        pesificar=False,
    )
    db.refresh(dia_usd)
    db.refresh(ap_usd)
    assert tx.billetera_id == dia_usd.id
    assert dia_usd.saldo_actual == Decimal("150.00")
    assert ap_usd.saldo_actual == Decimal("150.00")


def test_c4_pago_resumen_rechaza_inversion_y_permite_apartado_elegido(
    db: Session, persona_a: PersonaA
):
    """C.4: billetera elegida de inversión (ARS/USD/pesificar) da 400; apartado elegido paga."""
    uid = persona_a.usuario.id
    tarjeta_ars, _ = _crear_tarjeta_con_cuota(
        db, uid, persona_a.g1.id, Moneda.ARS, Decimal("12000.00")
    )

    # 1. Inversión ARS rechazada
    with pytest.raises(HTTPException) as exc_ars:
        pago_resumen_service.pagar_resumen_tarjeta(
            db=db,
            usuario_id=uid,
            tarjeta_id=tarjeta_ars.id,
            fecha_pago=HOY_TEST,
            fecha_resumen=VENCIMIENTO_RESUMEN,
            moneda=Moneda.ARS,
            billetera_id=persona_a.b1.id,
        )
    assert exc_ars.value.status_code == 400
    assert exc_ars.value.detail == ERR_NO_ADMITE

    # 2. Inversión USD rechazada (y pesificar desde inversión ARS rechazada)
    inv_usd = Billetera(
        id=uuid.uuid4(),
        usuario_id=uid,
        nombre="Balanz USD",
        moneda=Moneda.USD,
        saldo_inicial=Decimal("500.00"),
        saldo_actual=Decimal("500.00"),
        fecha_saldo=FECHA_SALDO_BASE,
        tiene_punto_partida=True,
        estado=EstadoBilletera.ACTIVA,
        entidad_id="balanz",
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        fecha_creacion=CREACION_BASE,
    )
    db.add(inv_usd)
    db.commit()

    tarjeta_usd, _ = _crear_tarjeta_con_cuota(
        db, uid, persona_a.g1.id, Moneda.USD, Decimal("30.00")
    )

    with pytest.raises(HTTPException) as exc_usd:
        pago_resumen_service.pagar_resumen_tarjeta(
            db=db,
            usuario_id=uid,
            tarjeta_id=tarjeta_usd.id,
            fecha_pago=HOY_TEST,
            fecha_resumen=VENCIMIENTO_RESUMEN,
            moneda=Moneda.USD,
            billetera_id=inv_usd.id,
            pesificar=False,
        )
    assert exc_usd.value.status_code == 400
    assert exc_usd.value.detail == ERR_NO_ADMITE

    with pytest.raises(HTTPException) as exc_pesif:
        pago_resumen_service.pagar_resumen_tarjeta(
            db=db,
            usuario_id=uid,
            tarjeta_id=tarjeta_usd.id,
            fecha_pago=HOY_TEST,
            fecha_resumen=VENCIMIENTO_RESUMEN,
            moneda=Moneda.USD,
            billetera_id=persona_a.b1.id,
            pesificar=True,
        )
    assert exc_pesif.value.status_code == 400
    assert exc_pesif.value.detail == ERR_NO_ADMITE

    # 3. Apartado G2 elegido a mano SÍ puede pagar
    tx = pago_resumen_service.pagar_resumen_tarjeta(
        db=db,
        usuario_id=uid,
        tarjeta_id=tarjeta_ars.id,
        fecha_pago=HOY_TEST,
        fecha_resumen=VENCIMIENTO_RESUMEN,
        moneda=Moneda.ARS,
        billetera_id=persona_a.g2.id,
    )
    db.refresh(persona_a.g2)
    assert tx.billetera_id == persona_a.g2.id
    assert persona_a.g2.saldo_actual == Decimal("38000.00")


def test_c5_prepagar_cuotas_rechaza_billetera_inversion(
    db: Session, persona_a: PersonaA
):
    """C.5: prepagar_grupo rechaza una cuenta con tipo_cuenta='inversion' con 400 exacto."""
    uid = persona_a.usuario.id
    _tarjeta, grupo = _crear_tarjeta_con_cuota(
        db, uid, persona_a.g1.id, Moneda.ARS, Decimal("15000.00")
    )

    with pytest.raises(HTTPException) as exc:
        cuotas_service.prepagar_grupo(
            db=db,
            grupo_id=grupo.id,
            usuario_id=uid,
            billetera_id=persona_a.b1.id,
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == ERR_NO_ADMITE
