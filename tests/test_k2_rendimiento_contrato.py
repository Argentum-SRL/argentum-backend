from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import sqlalchemy.types as types
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.services.dias_habiles_service as dias_habiles_srv
import app.services.historial_service as hist_srv
import app.services.transaccion_service as tx_srv
import app.utils.fecha as fecha_mod
from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app as fastapi_app
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.subcategoria import Subcategoria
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

HOY_CONTRATO = date(2026, 12, 1)
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# Topes máximos de consultas SQL tras la optimización de Parte P (RP.2).
MAX_SQL_MOVIMIENTOS = 17
MAX_SQL_TRANSACCIONES = 2
MAX_SQL_GRUPOS_CUOTAS = 5


def _uuid_det(nombre: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_DNS, f"argentum-k2-contrato-{nombre}")


def construir_escenario_60_movimientos(db: Session) -> Usuario:
    """Crea un usuario determinístico con 60 movimientos (tx, cuotas y reintegros)."""
    uid = _uuid_det("usuario")
    f_creacion = datetime(2026, 9, 1, 15, 0, 0, tzinfo=timezone.utc)

    usuario = Usuario(
        id=uid,
        email="k2.contrato@argentum.test",
        nombre="Contrato",
        apellido="Rendimiento",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        auth_provider=AuthProvider.EMAIL,
        email_verificado=True,
        onboarding_completo=True,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        moneda_principal=Moneda.ARS,
        fecha_registro=f_creacion,
    )
    db.add(usuario)

    cat_eg = Categoria(
        id=_uuid_det("cat-egreso"),
        nombre="Alimentación",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    cat_in = Categoria(
        id=_uuid_det("cat-ingreso"),
        nombre="Ingresos",
        tipo=TipoCategoria.INGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    sub_super = Subcategoria(
        id=_uuid_det("sub-super"),
        categoria_id=cat_eg.id,
        nombre="Supermercado",
    )
    db.add_all([cat_eg, cat_in, sub_super])

    billetera = Billetera(
        id=_uuid_det("billetera-galicia"),
        usuario_id=uid,
        nombre="Galicia",
        moneda=Moneda.ARS,
        es_principal=True,
        saldo_inicial=Decimal("500000.00"),
        saldo_actual=Decimal("420000.00"),
        fecha_saldo=date(2026, 9, 1),
        fecha_creacion=f_creacion,
        estado=EstadoBilletera.ACTIVA,
    )
    db.add(billetera)

    tarjeta = TarjetaCredito(
        id=_uuid_det("tarjeta-visa"),
        usuario_id=uid,
        billetera_id=billetera.id,
        nombre="•••• 4521",
        apodo="Visa Galicia",
        red=RedTarjeta.VISA,
        dia_cierre=20,
        dia_vencimiento=3,
        limite_credito=Decimal("3000000.00"),
        moneda=Moneda.ARS,
        estado=EstadoTarjeta.ACTIVA,
        fecha_creacion=f_creacion,
    )
    db.add(tarjeta)
    db.flush()

    # 45 transacciones simples (40 egresos + 5 ingresos), 4 de ellas con reintegro espejo
    base_fecha = date(2026, 10, 1)
    for idx in range(45):
        es_ingreso = idx % 9 == 0
        tx_id = _uuid_det(f"tx-{idx}")
        f_tx = base_fecha + timedelta(days=idx)
        dt_tx = datetime(
            f_tx.year, f_tx.month, f_tx.day, 15, idx % 60, 0, tzinfo=timezone.utc
        )
        tx = Transaccion(
            id=tx_id,
            usuario_id=uid,
            billetera_id=billetera.id,
            categoria_id=cat_in.id if es_ingreso else cat_eg.id,
            subcategoria_id=None if es_ingreso else sub_super.id,
            tipo=TipoTransaccion.INGRESO if es_ingreso else TipoTransaccion.EGRESO,
            monto=Decimal("50000.00") if es_ingreso else Decimal(f"{1000 + idx * 100}.00"),
            moneda=Moneda.ARS,
            descripcion=f"Movimiento contrato {idx + 1}",
            fecha=f_tx,
            metodo_pago=MetodoPago.TRANSFERENCIA if es_ingreso else MetodoPago.DEBITO,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            fecha_creacion=dt_tx,
        )
        db.add(tx)
        if not es_ingreso and idx in (1, 10, 20, 30):
            espejo = Transaccion(
                id=_uuid_det(f"tx-reintegro-{idx}"),
                usuario_id=uid,
                billetera_id=billetera.id,
                categoria_id=cat_in.id,
                tipo=TipoTransaccion.INGRESO,
                monto=Decimal("500.00"),
                moneda=Moneda.ARS,
                descripcion=f"Reintegro compra {idx + 1}",
                fecha=f_tx + timedelta(days=1),
                metodo_pago=MetodoPago.TRANSFERENCIA,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                reintegro_de_id=tx_id,
                tipo_espejo="reintegro",
                fecha_creacion=dt_tx + timedelta(hours=1),
            )
            db.add(espejo)

    # 3 grupos de cuotas x 3 cuotas (3 padres + 9 hijas = 12 registros -> total >= 60)
    for g_idx in range(3):
        gid = _uuid_det(f"grupo-{g_idx}")
        padre_id = _uuid_det(f"grupo-padre-{g_idx}")
        f_compra = date(2026, 10, 5 + g_idx * 5)
        dt_compra = datetime(
            f_compra.year, f_compra.month, f_compra.day, 15, 0, 0, tzinfo=timezone.utc
        )
        padre = Transaccion(
            id=padre_id,
            usuario_id=uid,
            billetera_id=billetera.id,
            tarjeta_id=tarjeta.id,
            categoria_id=cat_eg.id,
            subcategoria_id=sub_super.id,
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("90000.00"),
            moneda=Moneda.ARS,
            descripcion=f"Compra cuotas {g_idx + 1}",
            fecha=f_compra,
            metodo_pago=MetodoPago.CREDITO,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            es_padre_cuotas=True,
            grupo_cuotas_id=gid,
            fecha_creacion=dt_compra,
        )
        grupo = GrupoCuotas(
            id=gid,
            usuario_id=uid,
            tarjeta_id=tarjeta.id,
            transaccion_padre_id=padre_id,
            descripcion=f"Compra cuotas {g_idx + 1}",
            monto_total=Decimal("90000.00"),
            total_financiado=Decimal("90000.00"),
            cantidad_cuotas=3,
            moneda=Moneda.ARS,
            tiene_interes=False,
            estado=EstadoGrupoCuotas.ACTIVO,
            fecha_creacion=dt_compra,
        )
        db.add(padre)
        db.add(grupo)
        db.flush()

        for c_num in range(1, 4):
            hija_id = _uuid_det(f"grupo-{g_idx}-hija-{c_num}")
            f_vto = date(2026, 10 + c_num - 1 if c_num <= 2 else 12, 3)
            pagada = c_num == 1
            hija = Transaccion(
                id=hija_id,
                usuario_id=uid,
                billetera_id=billetera.id,
                tarjeta_id=tarjeta.id,
                categoria_id=cat_eg.id,
                subcategoria_id=sub_super.id,
                tipo=TipoTransaccion.EGRESO,
                monto=Decimal("30000.00"),
                moneda=Moneda.ARS,
                descripcion=f"Compra cuotas {g_idx + 1} ({c_num}/3)",
                fecha=f_vto,
                metodo_pago=MetodoPago.CREDITO,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                es_cuota_hija=True,
                grupo_cuotas_id=gid,
                fecha_creacion=dt_compra + timedelta(minutes=c_num),
            )
            cuota = Cuota(
                id=_uuid_det(f"grupo-{g_idx}-cuota-{c_num}"),
                grupo_id=gid,
                transaccion_id=hija_id,
                numero_cuota=c_num,
                monto_proyectado=Decimal("30000.00"),
                fecha_vencimiento=f_vto,
                pagada=pagada,
            )
            db.add_all([hija, cuota])

    db.commit()
    return usuario


def crear_entorno_contrato(monkeypatch: Any | None = None):
    """Crea motor SQLite en memoria + cliente FastAPI con hoy fijo."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid = types.Uuid.bind_processor

    def _safe_uuid(self, dialect):
        proc = orig_uuid(self, dialect)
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

    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    if monkeypatch is not None:
        monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid)
        monkeypatch.setattr(fecha_mod, "hoy_argentina", lambda: HOY_CONTRATO)
        monkeypatch.setattr(tx_srv, "_hoy_argentina", lambda: HOY_CONTRATO)
        monkeypatch.setattr(hist_srv, "hoy_argentina", lambda: HOY_CONTRATO)
        monkeypatch.setattr(dias_habiles_srv, "_obtener_feriados_db_sync", lambda _a: [])
    else:
        types.Uuid.bind_processor = _safe_uuid
        fecha_mod.hoy_argentina = lambda: HOY_CONTRATO
        tx_srv._hoy_argentina = lambda: HOY_CONTRATO
        hist_srv.hoy_argentina = lambda: HOY_CONTRATO
        dias_habiles_srv._obtener_feriados_db_sync = lambda _a: []

    dias_habiles_srv._feriados_cache.update(
        {2025: [], 2026: [], 2027: [], 2028: [], 2029: []}
    )

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionTesting = sessionmaker(
        autocommit=False, autoflush=False, expire_on_commit=False, bind=engine
    )

    seed_db = SessionTesting()
    usuario = construir_escenario_60_movimientos(seed_db)
    seed_db.expunge(usuario)
    seed_db.close()

    sql_counter = {"n": 0}

    @event.listens_for(engine, "before_cursor_execute")
    def _on_sql(_conn, _cursor, _stmt, _params, _ctx, _execmany):
        sql_counter["n"] += 1

    def _override_db():
        s = SessionTesting()
        try:
            yield s
        finally:
            s.close()

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = lambda: usuario
    client = TestClient(fastapi_app)

    def _cleanup():
        fastapi_app.dependency_overrides.clear()
        engine.dispose()
        if not had_sqlite and hasattr(JSONB, "_compiler_dispatcher"):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)

    return client, sql_counter, _cleanup


def _sin_agregados_de_tarjeta(url, filas):
    """Saca lo agregado el 28/12/2026: a dónde volvió el reintegro y la tarjeta de cada compra."""
    items = filas["items"] + filas["proximos"] if isinstance(filas, dict) else filas
    for fila in items:
        if url == "/grupos-cuotas":
            assert fila.pop("tarjeta_id")
        for dueno in (fila, fila.get("transaccion") or {}):
            if dueno.get("reintegro"):
                assert dueno["reintegro"].pop("destino") == "cuenta"
                assert dueno["reintegro"].pop("billetera_id")
                assert dueno["reintegro"].pop("moneda") == dueno["moneda"]
                assert dueno["reintegro"].pop("monto_pesos") is None
    return filas


def _sin_campos_nuevos(valor):
    """Saca, si vienen vacíos, los campos posteriores a la referencia: deudas, compra en un pago y presupuesto elegido."""
    if isinstance(valor, list):
        return [_sin_campos_nuevos(v) for v in valor]
    if isinstance(valor, dict):
        return {
            k: _sin_campos_nuevos(v)
            for k, v in valor.items()
            if not (
                (
                    k in ("rol_deuda", "movimiento_deuda_id", "cuenta_el", "fecha_compra", "presupuesto_id",
                          "monto_dolares", "pagado_en_pesos")
                    and v is None
                )
                or (k in ("excluir_presupuestos", "pesos_estimados") and v is False)
            )
        }
    return valor


def test_rp1_respuestas_identicas_a_fixtures_de_referencia(monkeypatch):
    """RP.1: /movimientos, /transacciones y /grupos-cuotas coinciden con JSON de referencia."""
    client, _counter, cleanup = crear_entorno_contrato(monkeypatch)
    try:
        casos = [
            ("/movimientos", "k2_referencia_movimientos.json"),
            ("/transacciones", "k2_referencia_transacciones.json"),
            ("/grupos-cuotas", "k2_referencia_grupos_cuotas.json"),
        ]
        for url, nombre_fixture in casos:
            ruta = FIXTURES_DIR / nombre_fixture
            assert ruta.exists(), f"Falta fixture de referencia: {ruta}"
            esperado = json.loads(ruta.read_text(encoding="utf-8"))
            resp = client.get(url)
            assert resp.status_code == 200
            obtenido = _sin_agregados_de_tarjeta(url, _sin_campos_nuevos(resp.json()))
            assert obtenido == esperado, f"Respuesta distinta en {url}"
    finally:
        cleanup()


def test_rp2_cantidad_consultas_sql_acotada(monkeypatch):
    """RP.2: cantidad de consultas SQL por llamada <= tope medido tras optimizar."""
    client, sql_counter, cleanup = crear_entorno_contrato(monkeypatch)
    try:
        topes = [
            ("/movimientos", MAX_SQL_MOVIMIENTOS),
            ("/transacciones", MAX_SQL_TRANSACCIONES),
            ("/grupos-cuotas", MAX_SQL_GRUPOS_CUOTAS),
        ]
        for url, tope in topes:
            sql_counter["n"] = 0
            resp = client.get(url)
            assert resp.status_code == 200
            assert sql_counter["n"] <= tope, (
                f"{url} ejecutó {sql_counter['n']} consultas SQL (tope: {tope})"
            )
    finally:
        cleanup()
