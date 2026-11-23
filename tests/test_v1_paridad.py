# -*- coding: utf-8 -*-
"""tests/test_v1_paridad.py — Paridad estricta Web vs WhatsApp (TPA1 y TPA2)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import random
import sqlite3
from unittest.mock import patch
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
from app.core.limiter import limiter
from app.core.reglas_texto_wpp import partir_lineas_wpp
from app.main import app
from app.models.expectativa_inflacion import ExpectativaInflacion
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
from app.routers.whatsapp.handlers_permitirse import armar_respuesta_permitirse
from app.utils.fecha import TZ_ARGENTINA
from tests.test_permitirse_personas_t1 import (
    CICLOS_CERRADOS,
    _agregar_tx,
    _armar_pa_juan,
    _cats,
    _crear_billetera,
    _crear_usuario,
    _seed_basico,
)
from app.models.transaccion import TipoTransaccion

HOY_FIJO = date(2026, 11, 17)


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
        "app.services.tools_service",
        "app.services.inflacion_esperada_service",
        "app.services.conveniencia_motor",
        "app.services.cotizacion_reciente",
        "app.services.permitirse_service",
        "app.services.fin_de_mes_service",
        "app.services.frescura_service",
        "app.services.compromisos_service",
        "app.services.ingreso_habitual_service",
        "app.services.definiciones_service",
        "app.services.pagos_proximos_service",
        "app.services.dolar_service",
    ):
        monkeypatch.setattr(f"{mod}.hoy_argentina", lambda: HOY_FIJO, raising=False)

    yield

    if not had_sqlite:
        if (
            hasattr(JSONB, "_compiler_dispatcher")
            and hasattr(JSONB._compiler_dispatcher, "specs")
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture(name="db")
def db_fixture():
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

    _seed_basico(db)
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
    db.commit()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def _ctx(db: Session, usuario: Usuario, texto: str, wamid: str) -> ContextoMensaje:
    return ContextoMensaje(
        datos_mensaje={},
        msg={},
        wamid=wamid,
        from_number="+5491100005555",
        msg_type="text",
        t_inicio=0.0,
        db=db,
        usuario=usuario,
        mensaje_texto=texto,
    )


def _formatear_monto_wpp(rng: random.Random, val: int, moneda: str) -> str:
    if moneda == "USD":
        op = rng.choice(["prefix", "palabras"])
        if op == "prefix":
            return f"US${val}"
        return f"{val} dólares"
    op = rng.choice(["mil", "lucas", "puntos"])
    if op == "mil" and val % 1000 == 0:
        return f"{val // 1000} mil"
    if op == "lucas" and val % 1000 == 0:
        return f"{val // 1000} lucas"
    return f"{val:,}".replace(",", ".")


def test_tpa1_paridad_conveniencia_400(db: Session):
    rng = random.Random(2026)
    usuario = Usuario(
        id=uuid4(),
        email="paridad_conv@argentum.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        telefono="+5491100005555",
        telefono_normalizado="5491100005555",
        telefono_verificado=True,
        fecha_registro=datetime(2026, 3, 1, 10, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(usuario)
    db.commit()

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: usuario

    combos = [("ARS", "ARS"), ("USD", "ARS"), ("ARS", "USD"), ("USD", "USD")]
    try:
        with TestClient(app) as client, patch(
            "app.services.whatsapp_service.enviar_whatsapp"
        ) as mock_envio:
            for idx in range(400):
                mon_cont, mon_cuo = combos[idx % 4]
                sin_int = (idx % 5 == 0)
                if sin_int:
                    mon_cuo = mon_cont
                contado = (
                    rng.randint(200, 3000)
                    if mon_cont == "USD"
                    else rng.randint(50, 2000) * 1000
                )
                cant = rng.choice([2, 3, 6, 9, 12, 18, 24])
                cuota = (
                    rng.randint(20, 400)
                    if mon_cuo == "USD"
                    else rng.randint(5, 250) * 1000
                )

                txt_cont = _formatear_monto_wpp(rng, contado, mon_cont)
                if sin_int:
                    msg = f"me conviene {txt_cont} contado o {cant} cuotas sin interés"
                    payload = {
                        "precio_contado": contado,
                        "moneda_contado": mon_cont,
                        "cantidad_cuotas": cant,
                        "sin_interes": True,
                        "moneda_cuotas": mon_cuo,
                    }
                else:
                    txt_cuo = _formatear_monto_wpp(rng, cuota, mon_cuo)
                    msg = f"me conviene {txt_cont} contado o {cant} cuotas de {txt_cuo}"
                    payload = {
                        "precio_contado": contado,
                        "moneda_contado": mon_cont,
                        "cantidad_cuotas": cant,
                        "valor_cuota": cuota,
                        "moneda_cuotas": mon_cuo,
                    }

                mock_envio.reset_mock()
                ctx = _ctx(db, usuario, msg, f"tpa1_{idx}")
                procesar_estados_y_handlers_deterministicos(ctx)
                assert ctx.terminado is True
                mock_envio.assert_called_once()
                wpp_resp = mock_envio.call_args[0][1]

                api_r = client.post("/api/v1/tools/installment-convenience", json=payload)
                assert api_r.status_code == 200, api_r.text
                d = api_r.json()["data"]
                lineas = [d["titulo"], d["linea_2"], d["linea_3"]]
                if d.get("linea_cotizacion"):
                    lineas.append(d["linea_cotizacion"])
                esp_wpp = partir_lineas_wpp("\n".join(lineas))
                assert wpp_resp == esp_wpp, f"#{idx} {msg!r}"
    finally:
        app.dependency_overrides.clear()


def _armar_pb_persona(db: Session) -> Usuario:
    c = _cats(db)
    u = _crear_usuario(db, "tpa2_pb@argentum.com", Moneda.ARS)
    cta_usd = _crear_billetera(db, u.id, "Cuenta dólares", Moneda.USD, Decimal("8000"))
    gal = _crear_billetera(db, u.id, "Galicia", Moneda.ARS, Decimal("300000"))
    for ini in CICLOS_CERRADOS:
        _agregar_tx(
            db, u.id, cta_usd.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.USD,
            Decimal("2500"), ini,
        )
        _agregar_tx(
            db, u.id, gal.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
            Decimal("1500000"), ini.replace(day=12),
        )
    _agregar_tx(
        db, u.id, cta_usd.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.USD,
        Decimal("2500"), date(2026, 11, 1),
    )
    _agregar_tx(
        db, u.id, gal.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
        Decimal("100000"), date(2026, 11, 15),
    )
    db.commit()
    return u


def _armar_ph_persona(db: Session) -> Usuario:
    c = _cats(db)
    u = _crear_usuario(db, "tpa2_ph@argentum.com", Moneda.USD)
    cta_usd = _crear_billetera(db, u.id, "Cuenta dólares", Moneda.USD, Decimal("5000"))
    for ini in CICLOS_CERRADOS:
        _agregar_tx(
            db, u.id, cta_usd.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.USD,
            Decimal("2000"), ini,
        )
        _agregar_tx(
            db, u.id, cta_usd.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.USD,
            Decimal("800"), ini.replace(day=10),
        )
    _agregar_tx(
        db, u.id, cta_usd.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.USD,
        Decimal("2000"), date(2026, 11, 1),
    )
    _agregar_tx(
        db, u.id, cta_usd.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.USD,
        Decimal("100"), date(2026, 11, 15),
    )
    db.commit()
    return u


def test_tpa2_paridad_permitirse_300(db: Session):
    rng = random.Random(2026)
    personas = [_armar_pa_juan(db), _armar_pb_persona(db), _armar_ph_persona(db)]
    for u in personas:
        u.telefono = f"+54911{rng.randint(10000000, 99999999)}"
        u.telefono_verificado = True
    db.commit()

    idx_persona = [0]
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: personas[idx_persona[0]]

    try:
        with TestClient(app) as client, patch(
            "app.services.whatsapp_service.enviar_whatsapp"
        ) as mock_envio:
            for idx in range(300):
                p_i = idx % 3
                idx_persona[0] = p_i
                usuario = personas[p_i]

                moneda = "USD" if (idx % 2 == 1) else "ARS"
                modo = rng.choice(["contado", "cuotas", "mensual"])
                cuotas = rng.choice([3, 6, 12]) if modo == "cuotas" else 1
                precio = (
                    rng.choice([50, 150, 500, 1500])
                    if moneda == "USD"
                    else rng.choice([30, 80, 200, 600, 1500]) * 1000
                )
                txt_p = (
                    f"{precio} dólares"
                    if moneda == "USD"
                    else f"{precio // 1000} mil"
                )
                if modo == "contado":
                    msg = f"me puedo permitir una compra de {txt_p}?"
                elif modo == "cuotas":
                    msg = f"me puedo permitir algo de {txt_p} en {cuotas} cuotas?"
                else:
                    msg = f"me puedo permitir pagar {txt_p} por mes?"

                mock_envio.reset_mock()
                ctx = _ctx(db, usuario, msg, f"tpa2_{idx}")
                procesar_estados_y_handlers_deterministicos(ctx)
                assert ctx.terminado is True
                mock_envio.assert_called_once()
                wpp_resp = mock_envio.call_args[0][1]

                api_r = client.post(
                    "/api/v1/tools/can-afford",
                    json={
                        "precio_total": precio,
                        "modo": modo,
                        "cantidad_cuotas": cuotas,
                        "tiene_interes": False,
                        "moneda": moneda,
                    },
                )
                assert api_r.status_code == 200, api_r.text
                web_data = api_r.json()["data"]
                esp_wpp = armar_respuesta_permitirse(
                    web_data,
                    {
                        "modo": modo,
                        "cantidad_cuotas": cuotas,
                        "nota_interes": False,
                        "moneda": moneda,
                    },
                )
                assert wpp_resp == esp_wpp, f"#{idx} {msg!r}"
                assert web_data["titulo"] in wpp_resp or web_data["resultado"] == "no_alcanza"
    finally:
        app.dependency_overrides.clear()
