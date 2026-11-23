# -*- coding: utf-8 -*-
"""tests/test_v1_frases.py — Batería de 194 frases de WhatsApp (TF1 a TF3)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch
import uuid
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.core.limiter import limiter
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.expectativa_inflacion import ExpectativaInflacion
from app.models.subcategoria import EstadoSubcategoria, Subcategoria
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
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.etapa_handlers import (
    procesar_estados_y_handlers_deterministicos,
)
from app.routers.whatsapp.etapa_ia import procesar_llamada_ia_y_normalizacion
from app.routers.whatsapp.handlers_conveniencia import analizar_consulta_conveniencia
from app.routers.whatsapp.handlers_permitirse import detectar_consulta_permitirse
from app.utils.fecha import TZ_ARGENTINA

HOY_FIJO = date(2026, 11, 17)
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "frases_herramientas_v1.json"

INICIOS_VALIDOS = (
    "Te conviene",
    "Da casi lo mismo",
    "Te entra",
    "Solo tocando",
    "No te alcanza",
)


def _cargar_frases() -> list[dict]:
    with FIXTURE_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)["frases"]


@pytest.fixture(autouse=True)
def _compat_y_fecha(monkeypatch):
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

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    monkeypatch.setattr(limiter, "enabled", False)

    for mod in (
        "app.utils.fecha",
        "app.services.permitirse_service",
        "app.services.fin_de_mes_service",
        "app.services.frescura_service",
        "app.services.compromisos_service",
        "app.services.ingreso_habitual_service",
        "app.services.definiciones_service",
        "app.services.pagos_proximos_service",
        "app.services.dolar_service",
        "app.services.tools_service",
        "app.services.inflacion_esperada_service",
        "app.services.conveniencia_motor",
        "app.services.cotizacion_reciente",
    ):
        monkeypatch.setattr(f"{mod}.hoy_argentina", lambda: HOY_FIJO, raising=False)

    yield

    if not had_sqlite:
        if (
            hasattr(JSONB, "_compiler_dispatcher")
            and hasattr(JSONB._compiler_dispatcher, "specs")
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def _crear_sesion_y_usuario():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={
            "check_same_thread": False,
        },
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_cls()

    db.add(
        CotizacionDolar(
            fecha=HOY_FIJO,
            tipo="oficial",
            compra=Decimal("1400.00"),
            venta=Decimal("1450.00"),
            promedio=Decimal("1425.00"),
            fecha_registro=datetime(2026, 11, 17, 10, 0, tzinfo=TZ_ARGENTINA),
        )
    )
    for m_idx in range(1, 13):
        anio = HOY_FIJO.year + (HOY_FIJO.month + m_idx - 1) // 12
        mes = (HOY_FIJO.month + m_idx - 1) % 12 + 1
        db.add(
            ExpectativaInflacion(
                relevamiento="2026-10",
                periodo=f"{anio:04d}-{mes:02d}",
                valor=Decimal("2.0"),
            )
        )

    usuario = Usuario(
        id=uuid4(),
        email="frases_v1@argentum.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        telefono="+5491100009999",
        telefono_normalizado="5491100009999",
        telefono_verificado=True,
        fecha_registro=datetime(2026, 2, 1, 10, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(usuario)
    db.flush()

    billetera = Billetera(
        id=uuid4(),
        usuario_id=usuario.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        estado=EstadoBilletera.ACTIVA,
        es_inversion=False,
        saldo_actual=Decimal("800000.00"),
        saldo_inicial=Decimal("800000.00"),
        fecha_saldo=date(2026, 3, 1),
        tiene_punto_partida=True,
    )
    db.add(billetera)

    cat_ing = Categoria(
        id=uuid4(),
        nombre="Sueldo",
        tipo=TipoCategoria.INGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    cat_gas = Categoria(
        id=uuid4(),
        nombre="Varios",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    db.add(cat_ing)
    db.add(cat_gas)
    db.flush()

    sub_ing = Subcategoria(
        id=uuid4(),
        categoria_id=cat_ing.id,
        nombre="Sueldo",
        estado=EstadoSubcategoria.ACTIVA,
    )
    sub_gas = Subcategoria(
        id=uuid4(),
        categoria_id=cat_gas.id,
        nombre="Varios",
        estado=EstadoSubcategoria.ACTIVA,
    )
    db.add(sub_ing)
    db.add(sub_gas)
    db.flush()

    for mes in range(3, 11):
        db.add(
            Transaccion(
                id=uuid4(),
                usuario_id=usuario.id,
                billetera_id=billetera.id,
                categoria_id=cat_ing.id,
                subcategoria_id=sub_ing.id,
                tipo=TipoTransaccion.INGRESO,
                monto=Decimal("1500000.00"),
                moneda=Moneda.ARS,
                fecha=date(2026, mes, 5),
                descripcion="Sueldo mensual",
                metodo_pago=MetodoPago.TRANSFERENCIA,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            )
        )
        db.add(
            Transaccion(
                id=uuid4(),
                usuario_id=usuario.id,
                billetera_id=billetera.id,
                categoria_id=cat_gas.id,
                subcategoria_id=sub_gas.id,
                tipo=TipoTransaccion.EGRESO,
                monto=Decimal("900000.00"),
                moneda=Moneda.ARS,
                fecha=date(2026, mes, 15),
                descripcion="Gastos del mes",
                metodo_pago=MetodoPago.DEBITO,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            )
        )

    db.commit()
    return engine, db, usuario


@pytest.fixture(name="db_user")
def db_user_fixture():
    engine, db, usuario = _crear_sesion_y_usuario()
    try:
        yield db, usuario
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def _ctx(db: Session, usuario: Usuario, texto: str, wamid: str) -> ContextoMensaje:
    return ContextoMensaje(
        datos_mensaje={},
        msg={},
        wamid=wamid,
        from_number="+5491100009999",
        msg_type="text",
        t_inicio=0.0,
        db=db,
        usuario=usuario,
        mensaje_texto=texto,
    )


def _limpiar_pendientes(db: Session, usuario: Usuario) -> None:
    from app.models.conversacion_wpp import ConversacionWpp

    convs = db.query(ConversacionWpp).filter(
        ConversacionWpp.usuario_id == usuario.id,
        ConversacionWpp.slot_filling_activo.is_(True),
    ).all()
    for conv in convs:
        conv.slot_filling_activo = False
    db.commit()


def _evaluar_frase(texto: str, espera: dict) -> tuple[bool, dict | None, dict | None]:
    conv = analizar_consulta_conveniencia(texto)
    perm = detectar_consulta_permitirse(texto) if conv is None else None
    herr = espera["herramienta"]

    if herr is None:
        ok = conv is None and perm is None
        return ok, conv, perm

    if herr == "conveniencia":
        if conv is None:
            return False, conv, perm
        esp_cuota = espera["valor_cuota"]
        cuota_ok = (
            conv.get("valor_cuota") is None
            if esp_cuota is None
            else conv.get("valor_cuota") == Decimal(str(esp_cuota))
        )
        esp_contado = Decimal(str(espera["precio_contado"]))
        ok = (
            conv.get("falta") == espera["falta"]
            and conv.get("precio_contado") == esp_contado
            and conv.get("moneda_contado") == espera["moneda_contado"]
            and conv.get("cantidad_cuotas") == espera["cantidad_cuotas"]
            and cuota_ok
            and conv.get("moneda_cuotas") == espera["moneda_cuotas"]
            and bool(conv.get("sin_interes")) is bool(espera["sin_interes"])
        )
        return ok, conv, perm

    if conv is not None or perm is None:
        return False, conv, perm

    if espera["falta"] is not None:
        return perm.get("falta") == espera["falta"], conv, perm

    ok = (
        perm.get("falta") is None
        and perm.get("precio") == Decimal(str(espera["precio"]))
        and perm.get("modo") == espera["modo"]
        and perm.get("cantidad_cuotas") == espera["cantidad_cuotas"]
        and perm.get("moneda") == espera["moneda"]
    )
    return ok, conv, perm


def test_tf1_todas_las_frases():
    frases = _cargar_frases()
    conteo = {
        "HC": [0, 0],
        "HP": [0, 0],
        "HN": [0, 0],
    }
    fallos: list[str] = []

    for item in frases:
        fid = item["id"]
        grupo = fid[:2]
        conteo[grupo][0] += 1
        ok, conv, perm = _evaluar_frase(item["texto"], item["espera"])
        if not ok:
            conteo[grupo][1] += 1
            fallos.append(
                f"{fid} ({item['texto']!r}): espera={item['espera']} "
                f"conv={conv} perm={perm}"
            )

    for grupo in ("HC", "HP", "HN"):
        prob, mal = conteo[grupo]
        print(f"[TF1 {grupo}] probadas={prob} fallaron={mal}")
    for detalle in fallos:
        print(f"  FALLO {detalle}")

    assert not fallos, f"Fallaron {len(fallos)} de {len(frases)} frases"


def test_tf2_flujo_pendiente_whatsapp(db_user):
    db, usuario = db_user
    frases = _cargar_frases()
    incompletas = [f for f in frases if f["espera"].get("falta") is not None]
    assert incompletas

    with patch("app.services.whatsapp_service.enviar_whatsapp") as mock_envio, patch(
        "app.services.ai_service.procesar_mensaje",
        side_effect=AssertionError("No debe llegar a la IA"),
    ):
        for idx, item in enumerate(incompletas):
            _limpiar_pendientes(db, usuario)
            mock_envio.reset_mock()
            ctx1 = _ctx(db, usuario, item["texto"], f"tf2_{idx}_a")
            procesar_estados_y_handlers_deterministicos(ctx1)
            assert ctx1.terminado is True, f"No terminó paso 1: {item['id']}"
            assert mock_envio.call_count == 1
            preg = mock_envio.call_args[0][1]

            falta = item["espera"]["falta"]
            herr = item["espera"]["herramienta"]
            if herr == "conveniencia":
                assert "cuota" in preg.lower()
                resp2 = "de 50 mil"
            elif falta == "precio":
                assert "sale" in preg.lower() or "cuánto" in preg.lower()
                resp2 = "300 mil"
            else:
                assert "cuota" in preg.lower()
                resp2 = "6 cuotas"

            mock_envio.reset_mock()
            ctx2 = _ctx(db, usuario, resp2, f"tf2_{idx}_b")
            procesar_estados_y_handlers_deterministicos(ctx2)
            assert ctx2.terminado is True, f"No terminó paso 2: {item['id']}"
            assert mock_envio.call_count == 1
            txt2 = mock_envio.call_args[0][1]
            assert txt2.startswith(INICIOS_VALIDOS), f"{item['id']} -> {txt2!r}"
            for linea in txt2.splitlines():
                assert len(linea) <= 90

        # Caso explícito de dólares en respuesta pendiente (TD2)
        _limpiar_pendientes(db, usuario)
        mock_envio.reset_mock()
        c1 = _ctx(db, usuario, "me conviene US$1000 contado o 12 cuotas?", "tf2_usd_1")
        procesar_estados_y_handlers_deterministicos(c1)
        assert c1.terminado is True
        mock_envio.reset_mock()
        c2 = _ctx(db, usuario, "de 90 dólares", "tf2_usd_2")
        procesar_estados_y_handlers_deterministicos(c2)
        assert c2.terminado is True
        mock_envio.assert_called_once()
        assert mock_envio.call_args[0][1] == (
            "Te conviene de contado.\n"
            "12 cuotas de US$90 son US$1.080: US$80 más que de contado (8%).\n"
            "En dólares no hay inflación que achique las cuotas."
        )


def test_tf3_completas_whatsapp_sin_ia(db_user):
    db, usuario = db_user
    frases = _cargar_frases()
    completas = [
        f
        for f in frases
        if f["espera"]["herramienta"] in ("conveniencia", "permitirse")
        and f["espera"].get("falta") is None
    ]
    assert completas

    with patch("app.services.whatsapp_service.enviar_whatsapp") as mock_envio, patch(
        "app.services.ai_service.procesar_mensaje",
        side_effect=AssertionError("No debe llegar a la IA"),
    ):
        for idx, item in enumerate(completas):
            _limpiar_pendientes(db, usuario)
            mock_envio.reset_mock()
            ctx = _ctx(db, usuario, item["texto"], f"tf3_{idx}")
            procesar_estados_y_handlers_deterministicos(ctx)
            if not ctx.terminado:
                procesar_llamada_ia_y_normalizacion(ctx)
            assert ctx.terminado is True, f"No terminó en handler: {item['id']}"
            assert mock_envio.call_count == 1, f"Envíos != 1 en {item['id']}"
            resp = mock_envio.call_args[0][1]
            for linea in resp.splitlines():
                assert len(linea) <= 90, f"Línea > 90 en {item['id']}: {linea!r}"
