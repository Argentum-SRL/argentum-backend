# -*- coding: utf-8 -*-
"""tests/test_v1_dolares.py — Casos exactos TD1..TD9, TR1, TR2 y TP1."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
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
from app.main import app as fastapi_app
from app.models.billetera import Billetera, EstadoBilletera
from app.models.cotizacion_dolar import CotizacionDolar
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
from app.routers.whatsapp.handlers_conveniencia import manejar_consulta_conveniencia
from app.routers.whatsapp.handlers_permitirse import manejar_consulta_permitirse
from app.services.cotizacion_reciente import TEXTO_SIN_DOLAR
from app.utils.fecha import TZ_ARGENTINA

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


def _seed_expectativas(db: Session, tasas: list[Decimal]) -> None:
    db.query(ExpectativaInflacion).delete()
    for m_idx in range(1, 13):
        anio = HOY_FIJO.year + (HOY_FIJO.month + m_idx - 1) // 12
        mes = (HOY_FIJO.month + m_idx - 1) % 12 + 1
        val = tasas[m_idx - 1] if m_idx - 1 < len(tasas) else tasas[-1]
        db.add(
            ExpectativaInflacion(
                relevamiento="2026-10",
                periodo=f"{anio:04d}-{mes:02d}",
                valor=val,
            )
        )
    db.commit()


def _seed_cotizacion(
    db: Session,
    fecha: date,
    compra: Decimal = Decimal("1400.00"),
    venta: Decimal = Decimal("1450.00"),
) -> None:
    db.query(CotizacionDolar).delete()
    db.add(
        CotizacionDolar(
            fecha=fecha,
            tipo="oficial",
            compra=compra,
            venta=venta,
            promedio=((compra + venta) / Decimal("2")).quantize(Decimal("0.01")),
            fecha_registro=datetime(
                fecha.year,
                fecha.month,
                fecha.day,
                10,
                0,
                tzinfo=TZ_ARGENTINA,
            ),
        )
    )
    db.commit()


@pytest.fixture(name="env")
def env_fixture():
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

    _seed_expectativas(db, [Decimal("2.0")])
    _seed_cotizacion(db, HOY_FIJO)

    usuario = Usuario(
        id=uuid4(),
        email="dolares_v1@argentum.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        telefono="+5491100004444",
        telefono_normalizado="5491100004444",
        telefono_verificado=True,
        fecha_registro=datetime(2026, 3, 1, 10, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(usuario)
    db.flush()
    db.add(
        Billetera(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre="Galicia",
            moneda=Moneda.ARS,
            estado=EstadoBilletera.ACTIVA,
            es_inversion=False,
            saldo_actual=Decimal("300000.00"),
            saldo_inicial=Decimal("300000.00"),
            fecha_saldo=date(2026, 3, 1),
            tiene_punto_partida=True,
        )
    )
    db.commit()

    fastapi_app.dependency_overrides[get_db] = lambda: db
    fastapi_app.dependency_overrides[get_current_user] = lambda: usuario
    with TestClient(fastapi_app) as client:
        yield db, usuario, client
    fastapi_app.dependency_overrides.clear()
    db.close()
    Base.metadata.drop_all(bind=engine)


def _ctx(db: Session, usuario: Usuario, texto: str, wamid: str) -> ContextoMensaje:
    return ContextoMensaje(
        datos_mensaje={},
        msg={},
        wamid=wamid,
        from_number="+5491100004444",
        msg_type="text",
        t_inicio=0.0,
        db=db,
        usuario=usuario,
        mensaje_texto=texto,
    )


def test_td1_contado_usd_cuotas_ars(env):
    _, _, client = env
    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 12,
            "valor_cuota": 130000,
            "moneda_cuotas": "ARS",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["contado_usado"] == 1450000.0
    assert d["precio_total_cuotas_nominal"] == 1560000.0
    assert d["costo_real_cuotas"] == 1374794.36
    assert d["resultado"] == "conviene_cuotas"
    assert d["titulo"] == "Te conviene en cuotas."
    assert (
        d["linea_2"]
        == "12 cuotas de $130.000 son $1.560.000: $110.000 más que de contado (8%)."
    )
    assert (
        d["linea_3"]
        == "Con la inflación que se espera, en plata de hoy son unos $1.375.000."
    )
    assert d["linea_cotizacion"] == "Lo calculé con el dólar oficial de hoy ($1.450)."


def test_td2_contado_usd_cuotas_usd(env):
    _, _, client = env
    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 12,
            "valor_cuota": 90,
            "moneda_cuotas": "USD",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["precio_total_cuotas_nominal"] == 1080.0
    assert d["costo_real_cuotas"] == 1080.0
    assert d["resultado"] == "conviene_contado"
    assert d["titulo"] == "Te conviene de contado."
    assert (
        d["linea_2"]
        == "12 cuotas de US$90 son US$1.080: US$80 más que de contado (8%)."
    )
    assert d["linea_3"] == "En dólares no hay inflación que achique las cuotas."
    assert d["linea_cotizacion"] is None


def test_td3_usd_indiferente(env):
    _, _, client = env
    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 10,
            "valor_cuota": 100,
            "moneda_cuotas": "USD",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["resultado"] == "indiferente"
    assert d["titulo"] == "Da casi lo mismo."
    assert d["linea_2"] == "10 cuotas de US$100 son US$1.000, lo mismo que de contado."
    assert d["linea_3"] == "En dólares no hay inflación que achique las cuotas."


def test_td4_contado_ars_cuotas_usd(env):
    _, _, client = env
    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1450000,
            "moneda_contado": "ARS",
            "cantidad_cuotas": 12,
            "valor_cuota": 100,
            "moneda_cuotas": "USD",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["contado_usado"] == 1000.0
    assert d["resultado"] == "conviene_contado"
    assert (
        d["linea_2"]
        == "12 cuotas de US$100 son US$1.200: US$200 más que de contado (20%)."
    )
    assert d["linea_cotizacion"] == "Lo calculé con el dólar oficial de hoy ($1.450)."


def test_td5_sin_cotizacion_web_y_wpp(env):
    db, usuario, client = env
    db.query(CotizacionDolar).delete()
    db.commit()

    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 12,
            "valor_cuota": 130000,
            "moneda_cuotas": "ARS",
        },
    )
    assert r.status_code == 422
    assert r.json()["error"]["message"] == TEXTO_SIN_DOLAR

    with patch("app.services.whatsapp_service.enviar_whatsapp") as mock_envio:
        assert manejar_consulta_conveniencia(
            _ctx(db, usuario, "me conviene US$1000 de contado o 12 cuotas de 130 mil", "td5")
        )
        mock_envio.assert_called_once()
        assert mock_envio.call_args[0][1] == TEXTO_SIN_DOLAR


def test_td6_contado_usd_6_csi_en_pesos(env):
    db, _, client = env
    _seed_expectativas(
        db,
        [
            Decimal("2.5"),
            Decimal("2.4"),
            Decimal("2.3"),
            Decimal("2.2"),
            Decimal("2.1"),
            Decimal("2.0"),
        ],
    )
    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 6,
            "sin_interes": True,
            "moneda_cuotas": "ARS",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["valor_cuota"] == 241666.67
    assert d["precio_total_cuotas_nominal"] == 1450000.0
    assert d["costo_real_cuotas"] == 1338474.80
    assert d["resultado"] == "conviene_cuotas"
    assert (
        d["linea_2"]
        == "6 cuotas de $241.666,67 son $1.450.000, lo mismo que de contado."
    )
    assert (
        d["linea_3"]
        == "Con la inflación que se espera, en plata de hoy son unos $1.338.000."
    )


def test_td7_contado_usd_12_csi_en_dolares(env):
    _, _, client = env
    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 12,
            "sin_interes": True,
            "moneda_cuotas": "USD",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["valor_cuota"] == 83.33
    assert d["precio_total_cuotas_nominal"] == 1000.0
    assert d["resultado"] == "indiferente"
    assert d["linea_2"] == "12 cuotas de US$83,33 son US$1.000, lo mismo que de contado."


def test_td8_venta_con_centavos(env):
    db, _, client = env
    _seed_cotizacion(db, HOY_FIJO, Decimal("1400.00"), Decimal("1450.50"))
    r = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 12,
            "valor_cuota": 130000,
            "moneda_cuotas": "ARS",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["contado_usado"] == 1450500.0
    assert (
        d["linea_2"]
        == "12 cuotas de $130.000 son $1.560.000: $109.500 más que de contado (8%)."
    )
    assert d["linea_cotizacion"] == "Lo calculé con el dólar oficial de hoy ($1.450,50)."


def test_td9_ventana_cotizacion_7_vs_8_dias(env):
    db, _, client = env
    _seed_cotizacion(db, HOY_FIJO - timedelta(days=7))
    r7 = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 12,
            "valor_cuota": 130000,
            "moneda_cuotas": "ARS",
        },
    )
    assert r7.status_code == 200
    assert r7.json()["data"]["contado_usado"] == 1450000.0

    _seed_cotizacion(db, HOY_FIJO - timedelta(days=8))
    r8 = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 1000,
            "moneda_contado": "USD",
            "cantidad_cuotas": 12,
            "valor_cuota": 130000,
            "moneda_cuotas": "ARS",
        },
    )
    assert r8.status_code == 422
    assert r8.json()["error"]["message"] == TEXTO_SIN_DOLAR


def test_tr1_y_tr2_redondeo_y_menos_del_1_pct(env):
    _, _, client = env
    r1 = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 100000,
            "cantidad_cuotas": 3,
            "sin_interes": True,
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()["data"]
    assert d1["resultado"] == "conviene_cuotas"
    assert d1["linea_2"] == "3 cuotas de $33.333,33 son $100.000, lo mismo que de contado."
    assert (
        d1["linea_3"]
        == "Con la inflación que se espera, en plata de hoy son unos $96.000."
    )

    r2 = client.post(
        "/api/v1/tools/installment-convenience",
        json={
            "precio_contado": 499999,
            "cantidad_cuotas": 12,
            "valor_cuota": 41666.66,
        },
    )
    assert r2.status_code == 200
    d2 = r2.json()["data"]
    assert d2["linea_2"] == (
        "12 cuotas de $41.666,66 son $499.999,92: $0,92 más que de contado (menos del 1%)."
    )


def test_tp1_permitirse_sin_cotizacion(env):
    db, usuario, client = env
    con_cot = client.post(
        "/api/v1/tools/can-afford",
        json={
            "precio_total": 100000,
            "modo": "contado",
            "cantidad_cuotas": 1,
            "moneda": "ARS",
        },
    )
    assert con_cot.status_code == 200
    res_con_cot = con_cot.json()["data"]

    db.query(CotizacionDolar).delete()
    db.commit()

    r_usd = client.post(
        "/api/v1/tools/can-afford",
        json={
            "precio_total": 1000,
            "modo": "contado",
            "cantidad_cuotas": 1,
            "moneda": "USD",
        },
    )
    assert r_usd.status_code == 422
    assert r_usd.json()["error"]["message"] == TEXTO_SIN_DOLAR

    with patch("app.services.whatsapp_service.enviar_whatsapp") as mock_envio:
        assert manejar_consulta_permitirse(
            _ctx(db, usuario, "me puedo permitir un viaje de 1000 dólares?", "tp1")
        )
        mock_envio.assert_called_once()
        assert mock_envio.call_args[0][1] == TEXTO_SIN_DOLAR

    sin_cot = client.post(
        "/api/v1/tools/can-afford",
        json={
            "precio_total": 100000,
            "modo": "contado",
            "cantidad_cuotas": 1,
            "moneda": "ARS",
        },
    )
    assert sin_cot.status_code == 200
    res_sin_cot = sin_cot.json()["data"]
    assert res_sin_cot["resultado"] == res_con_cot["resultado"]
    assert res_sin_cot["titulo"] == res_con_cot["titulo"]
    assert res_sin_cot["linea_principal"] == res_con_cot["linea_principal"]
