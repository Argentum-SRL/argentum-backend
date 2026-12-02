# -*- coding: utf-8 -*-
"""Pruebas del cuadre de saldos de la cuenta demo (DC.1 a DC.9)."""
from __future__ import annotations

import ast
import sqlite3
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.services.dias_habiles_service
from app.models.billetera import Billetera, EstadoBilletera
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services import conciliacion_service, saldo_programado_service
from app.utils.fecha import TZ_ARGENTINA
from scripts.demo.cuadre_saldos_demo import cuadrar_saldos_demo
from scripts.demo.generador import ejecutar_crear, ejecutar_ponerse_al_dia
from scripts.demo.persona import EMAIL_DEMO
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

HOY_TEST = date(2026, 11, 2)
HOY_TEST_POST = date(2026, 12, 2)
PW_DEMO = "PruebaLocal1234!"
CENTAVO = Decimal("0.01")
CERO = Decimal("0.00")


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
    """Adapta SQLite en memoria igual que tests/test_demo_generador.py."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and hasattr(JSONB._compiler_dispatcher, "specs")
        and "sqlite" in JSONB._compiler_dispatcher.specs
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_processor = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        proc = orig_uuid_processor(self, dialect)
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

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    monkeypatch.setattr(
        app.services.dias_habiles_service,
        "_obtener_feriados_db_sync",
        lambda anio: [],
    )
    app.services.dias_habiles_service._feriados_cache.update(
        {2025: [], 2026: [], 2027: [], 2028: [], 2029: []}
    )

    mock_cot = SimpleNamespace(
        promedio=Decimal("1300.00"),
        venta=Decimal("1300.00"),
        compra=Decimal("1300.00"),
        tipo="tarjeta",
    )
    monkeypatch.setattr(
        "app.services.cobro_suscripcion_service.obtener_cotizacion_por_fecha",
        lambda db, tipo, fecha: mock_cot,
    )

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def crear_base_limpia() -> Session:
    """Crea una sesión SQLite en memoria con el esquema completo y categorías."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    from app.core.database import Base
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    sesion_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = sesion_cls()
    seed_categorias(session)
    return session


@pytest.fixture(name="db")
def db_fixture():
    session = crear_base_limpia()
    try:
        yield session
    finally:
        session.close()


def _obtener_usuario_demo(db: Session) -> Usuario:
    return db.execute(
        select(Usuario).where(Usuario.email == EMAIL_DEMO)
    ).scalar_one()


def _billeteras_usuario(db: Session, usuario_id: uuid.UUID) -> list[Billetera]:
    return db.execute(
        select(Billetera)
        .where(Billetera.usuario_id == usuario_id)
        .order_by(Billetera.nombre)
    ).scalars().all()


def _insertar_descuadre_transferencia(db: Session, usuario_id: uuid.UUID) -> None:
    """
    Inserta una TransferenciaInterna con fecha pasada (día 2 del mes de
    HOY_TEST_POST, Galicia -> Efectivo $90.000) sin mover saldo_actual, como
    hacía el generador viejo, para probar que cuadrar_saldos_demo corrige un
    descuadre conocido.
    """
    billeteras = {b.nombre: b for b in _billeteras_usuario(db, usuario_id)}
    tr = TransferenciaInterna(
        usuario_id=usuario_id,
        billetera_origen_id=billeteras["Galicia"].id,
        billetera_destino_id=billeteras["Efectivo"].id,
        monto=Decimal("90000.00"),
        moneda=Moneda.ARS,
        monto_origen=Decimal("90000.00"),
        monto_destino=Decimal("90000.00"),
        moneda_origen=Moneda.ARS,
        moneda_destino=Moneda.ARS,
        fecha=date(HOY_TEST_POST.year, HOY_TEST_POST.month, 2),
        notas="Descuadre manual de prueba (transferencia sin mover saldo)",
    )
    db.add(tr)
    db.commit()


def test_dc1_ponerse_al_dia_saldos_iguales_al_teorico(db: Session, monkeypatch):
    """DC.1: tras --ponerse-al-dia todas las billeteras coinciden con el teórico."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)

    fijar_hoy(monkeypatch, HOY_TEST_POST)
    ejecutar_ponerse_al_dia(db, hoy=HOY_TEST_POST)

    usuario = _obtener_usuario_demo(db)
    billeteras = _billeteras_usuario(db, usuario.id)

    discrepancias = []
    for b in billeteras:
        guardado = Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        teorico = conciliacion_service.calcular_saldo_teorico(
            db, b.id, hasta=HOY_TEST_POST
        ).quantize(CENTAVO)
        dif = guardado - teorico
        if dif != CERO:
            mon = b.moneda.value if hasattr(b.moneda, "value") else str(b.moneda)
            discrepancias.append(
                f"{b.nombre} ({mon}): guardado={guardado} "
                f"teorico={teorico} dif={dif}"
            )

    assert not discrepancias, (
        "Billeteras con descuadre tras ponerse al día:\n"
        + "\n".join(discrepancias)
    )


def test_dc2_resumen_ponerse_al_dia_incluye_cuadre_saldos(
    db: Session, monkeypatch
):
    """DC.2: el resumen trae cuadre_saldos con una fila por billetera."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)
    usuario_prev = _obtener_usuario_demo(db)
    # Armamos un descuadre manual (como el generador viejo) antes de cuadrar
    _insertar_descuadre_transferencia(db, usuario_prev.id)

    fijar_hoy(monkeypatch, HOY_TEST_POST)
    resumen = ejecutar_ponerse_al_dia(db, hoy=HOY_TEST_POST)

    assert "cuadre_saldos" in resumen
    cuadre = resumen["cuadre_saldos"]
    assert isinstance(cuadre, dict)
    assert cuadre["pendientes"] == 0
    filas = cuadre["filas"]
    usuario = _obtener_usuario_demo(db)
    billeteras = _billeteras_usuario(db, usuario.id)

    assert len(filas) == len(billeteras)
    nombres_billeteras = {b.nombre for b in billeteras}
    assert {f["nombre"] for f in filas} == nombres_billeteras

    saldo_final_por_nombre = {
        b.nombre: Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        for b in billeteras
    }
    diferencias_corregidas = [
        f["diferencia"] for f in filas if f["diferencia"] != CERO
    ]
    assert len(diferencias_corregidas) > 0

    suma_mostrada = sum(diferencias_corregidas, CERO)
    suma_efectiva = sum(
        (f["guardado"] - saldo_final_por_nombre[f["nombre"]] for f in filas),
        CERO,
    )
    assert suma_mostrada == suma_efectiva
    for f in filas:
        assert f["diferencia"] == f["guardado"] - f["teorico"]
        assert saldo_final_por_nombre[f["nombre"]] == f["teorico"]


def test_dc3_cuadrar_saldos_simulacion_no_modifica_guardados(
    db: Session, monkeypatch
):
    """DC.3: tras el job, aplicar=False da pendientes 0 y no toca saldos."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)

    fijar_hoy(monkeypatch, HOY_TEST_POST)
    saldo_programado_service.aplicar_movimientos_con_fecha_llegada(db)

    usuario = _obtener_usuario_demo(db)
    # Armamos un descuadre manual (como el generador viejo) antes de simular
    _insertar_descuadre_transferencia(db, usuario.id)
    saldos_antes = {
        b.id: Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        for b in _billeteras_usuario(db, usuario.id)
    }

    resultado = cuadrar_saldos_demo(
        db, usuario.id, hoy=HOY_TEST_POST, aplicar=False
    )

    assert resultado["pendientes"] == 0
    assert any(f["diferencia"] != CERO for f in resultado["filas"])
    for b in _billeteras_usuario(db, usuario.id):
        db.refresh(b)
        actual = Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        assert actual == saldos_antes[b.id]


def test_dc4_cuadrar_saldos_aplicar_deja_todas_en_cero(
    db: Session, monkeypatch
):
    """DC.4: tras el job, aplicar=True deja todas las diferencias en 0.00."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)
    usuario = _obtener_usuario_demo(db)

    fijar_hoy(monkeypatch, HOY_TEST_POST)
    saldo_programado_service.aplicar_movimientos_con_fecha_llegada(db)
    # Armamos un descuadre manual (como el generador viejo) antes de cuadrar
    _insertar_descuadre_transferencia(db, usuario.id)

    res_aplicado = cuadrar_saldos_demo(
        db, usuario.id, hoy=HOY_TEST_POST, aplicar=True
    )
    assert res_aplicado["pendientes"] == 0
    assert any(f["diferencia"] != CERO for f in res_aplicado["filas"])

    res_posterior = cuadrar_saldos_demo(
        db, usuario.id, hoy=HOY_TEST_POST, aplicar=False
    )
    assert res_posterior["pendientes"] == 0
    assert all(f["diferencia"] == CERO for f in res_posterior["filas"])


def test_dc5_otro_usuario_con_descuadre_no_se_modifica(
    db: Session, monkeypatch
):
    """DC.5: ejecutar_ponerse_al_dia no altera el saldo de otro usuario."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)

    otro_id = uuid4()
    otro = Usuario(
        id=otro_id,
        email="ajeno.cuadre@ejemplo.com",
        auth_provider=AuthProvider.EMAIL,
        password_hash="hash_dummy",
        nombre="Persona",
        apellido="Ajena",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
    )
    db.add(otro)
    saldo_descuadrado = Decimal("99999.00")
    billetera_ajena_id = uuid4()
    billetera_ajena = Billetera(
        id=billetera_ajena_id,
        usuario_id=otro_id,
        nombre="Caja Ajena",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("10000.00"),
        saldo_actual=saldo_descuadrado,
        es_principal=True,
        estado=EstadoBilletera.ACTIVA,
        fecha_creacion=datetime.now(timezone.utc),
    )
    db.add(billetera_ajena)
    db.commit()

    fijar_hoy(monkeypatch, HOY_TEST_POST)
    ejecutar_ponerse_al_dia(db, hoy=HOY_TEST_POST)

    db.expire_all()
    billetera_despues = db.get(Billetera, billetera_ajena_id)
    assert billetera_despues is not None
    actual = Decimal(str(billetera_despues.saldo_actual or 0)).quantize(CENTAVO)
    assert actual == saldo_descuadrado


def _bloque_siempre_retorna(sentencias: list[ast.stmt]) -> bool:
    """Indica si una secuencia de sentencias termina garantizando un return."""
    if not sentencias:
        return False
    ultima = sentencias[-1]
    if isinstance(ultima, ast.Return):
        return True
    if isinstance(ultima, ast.Try):
        cuerpo_ok = _bloque_siempre_retorna(ultima.body)
        handlers_ok = bool(ultima.handlers) and all(
            _bloque_siempre_retorna(h.body) for h in ultima.handlers
        )
        return cuerpo_ok and handlers_ok
    if isinstance(ultima, ast.If) and ultima.orelse:
        return _bloque_siempre_retorna(ultima.body) and _bloque_siempre_retorna(
            ultima.orelse
        )
    return False


def _buscar_codigo_tras_return(sentencias: list[ast.stmt]) -> list[int]:
    """Devuelve líneas de sentencias ubicadas después de un retorno incondicional."""
    hallazgos: list[int] = []
    for idx, stmt in enumerate(sentencias):
        if _bloque_siempre_retorna([stmt]) and idx < len(sentencias) - 1:
            hallazgos.append(sentencias[idx + 1].lineno)
        if isinstance(stmt, ast.Try):
            hallazgos.extend(_buscar_codigo_tras_return(stmt.body))
            for handler in stmt.handlers:
                hallazgos.extend(_buscar_codigo_tras_return(handler.body))
            hallazgos.extend(_buscar_codigo_tras_return(stmt.orelse))
            hallazgos.extend(_buscar_codigo_tras_return(stmt.finalbody))
        elif isinstance(stmt, (ast.If, ast.For, ast.While)):
            hallazgos.extend(_buscar_codigo_tras_return(stmt.body))
            hallazgos.extend(_buscar_codigo_tras_return(stmt.orelse))
        elif isinstance(stmt, ast.With):
            hallazgos.extend(_buscar_codigo_tras_return(stmt.body))
    return hallazgos


def test_dc6_estatico_sin_sentencias_despues_de_return():
    """DC.6: _crear_transferencia_demo no tiene sentencias tras su último return."""
    ruta = (
        Path(__file__).resolve().parent.parent
        / "scripts"
        / "demo"
        / "generador.py"
    )
    arbol = ast.parse(ruta.read_text(encoding="utf-8"), filename=str(ruta))
    funcion = None
    for nodo in ast.walk(arbol):
        if (
            isinstance(nodo, ast.FunctionDef)
            and nodo.name == "_crear_transferencia_demo"
        ):
            funcion = nodo
            break

    assert funcion is not None, "No se encontró _crear_transferencia_demo"
    muertas = _buscar_codigo_tras_return(funcion.body)
    assert muertas == [], (
        f"_crear_transferencia_demo tiene sentencias inalcanzables en líneas: "
        f"{muertas}"
    )


def test_dc7_frena_si_hay_pendientes_sin_aplicar(
    db: Session, monkeypatch
):
    """DC.7: sin correr el job, aplicar=True lanza ValueError y no toca saldos."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)
    usuario = _obtener_usuario_demo(db)

    # Verificamos si existen pendientes naturales en el tramo; si no hay,
    # no creamos datos extra hasta confirmar.
    fijar_hoy(monkeypatch, HOY_TEST_POST)
    previo = cuadrar_saldos_demo(
        db, usuario.id, hoy=HOY_TEST_POST, aplicar=False
    )
    assert previo["pendientes"] > 0

    saldos_antes = {
        b.id: Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        for b in _billeteras_usuario(db, usuario.id)
    }

    msg_esperado = (
        "Hay movimientos con fecha que ya llegó sin aplicar; "
        "corré primero --ponerse-al-dia."
    )
    with pytest.raises(ValueError) as exc_info:
        cuadrar_saldos_demo(
            db, usuario.id, hoy=HOY_TEST_POST, aplicar=True
        )
    assert str(exc_info.value) == msg_esperado

    for b in _billeteras_usuario(db, usuario.id):
        db.refresh(b)
        actual = Decimal(str(b.saldo_actual or 0)).quantize(CENTAVO)
        assert actual == saldos_antes[b.id]


def test_dc8_pendientes_excluye_credito_y_verificacion_pendiente(
    db: Session, monkeypatch
):
    """DC.8: transacciones CREDITO o PENDIENTE no cuentan como pendientes."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)
    usuario = _obtener_usuario_demo(db)

    fijar_hoy(monkeypatch, HOY_TEST_POST)
    saldo_programado_service.aplicar_movimientos_con_fecha_llegada(db)

    galicia = next(
        b for b in _billeteras_usuario(db, usuario.id) if b.nombre == "Galicia"
    )
    fecha_tx = date(2026, 11, 15)
    creada_en = datetime(2026, 11, 15, 12, 0, tzinfo=TZ_ARGENTINA)
    tx_credito = Transaccion(
        id=uuid4(),
        usuario_id=usuario.id,
        billetera_id=galicia.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("1500.00"),
        moneda=Moneda.ARS,
        fecha=fecha_tx,
        descripcion="Compra crédito sin aplicar",
        metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        saldo_aplicado=False,
        fecha_creacion=creada_en,
    )
    tx_pendiente = Transaccion(
        id=uuid4(),
        usuario_id=usuario.id,
        billetera_id=galicia.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("1800.00"),
        moneda=Moneda.ARS,
        fecha=fecha_tx,
        descripcion="Movimiento pendiente de verificación",
        metodo_pago=MetodoPago.DEBITO,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
        saldo_aplicado=False,
        fecha_creacion=creada_en,
    )
    db.add(tx_credito)
    db.add(tx_pendiente)
    db.commit()

    resultado = cuadrar_saldos_demo(
        db, usuario.id, hoy=HOY_TEST_POST, aplicar=False
    )
    assert resultado["pendientes"] == 0


def test_dc9_pendientes_filtra_por_usuario(
    db: Session, monkeypatch
):
    """DC.9: pendientes de otro usuario no cuentan en el cuadre de la demo."""
    fijar_hoy(monkeypatch, HOY_TEST)
    ejecutar_crear(db, password=PW_DEMO, hoy=HOY_TEST)
    usuario = _obtener_usuario_demo(db)

    fijar_hoy(monkeypatch, HOY_TEST_POST)
    saldo_programado_service.aplicar_movimientos_con_fecha_llegada(db)

    otro_id = uuid4()
    otro = Usuario(
        id=otro_id,
        email="ajeno.pendientes@ejemplo.com",
        auth_provider=AuthProvider.EMAIL,
        password_hash="hash_dummy",
        nombre="Otra",
        apellido="Persona",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
    )
    db.add(otro)
    billetera_ajena_id = uuid4()
    creada_en = datetime(2026, 11, 15, 12, 0, tzinfo=TZ_ARGENTINA)
    billetera_ajena = Billetera(
        id=billetera_ajena_id,
        usuario_id=otro_id,
        nombre="Caja Ajena",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("10000.00"),
        saldo_actual=Decimal("10000.00"),
        es_principal=True,
        estado=EstadoBilletera.ACTIVA,
        fecha_creacion=creada_en,
    )
    db.add(billetera_ajena)
    tx_ajena = Transaccion(
        id=uuid4(),
        usuario_id=otro_id,
        billetera_id=billetera_ajena_id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("2500.00"),
        moneda=Moneda.ARS,
        fecha=date(2026, 11, 15),
        descripcion="Gasto ajeno sin aplicar",
        metodo_pago=MetodoPago.DEBITO,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        saldo_aplicado=False,
        fecha_creacion=creada_en,
    )
    db.add(tx_ajena)
    db.commit()

    resultado = cuadrar_saldos_demo(
        db, usuario.id, hoy=HOY_TEST_POST, aplicar=False
    )
    assert resultado["pendientes"] == 0
