# -*- coding: utf-8 -*-
"""tests/test_v1b_registro.py — Pruebas puras de D-V1B (registro en pasado no es consulta)."""
from __future__ import annotations

from decimal import Decimal
import pytest

from app.routers.whatsapp.handlers_conveniencia import analizar_consulta_conveniencia
from app.routers.whatsapp.handlers_permitirse import detectar_consulta_permitirse

# T1: frases que cuentan una compra ya hecha (nunca son consulta de cuotas vs contado ni permitirse)
FRASES_T1 = [
    "la tele salió 600 mil en 6 cuotas con la amex, de contado era 520 mil",
    "me salió 300 mil en 3 cuotas, de contado era 270 mil",
    "saqué la heladera en 12 cuotas de 80 mil, de contado estaba 800 mil",
    "compramos el sillón en 6 cuotas de 50 mil, contado salía 270 mil",
    "pagamos 6 cuotas de 40 mil, en efectivo era 220 mil",
    "me costó 12 cuotas de 30 mil, de contado eran 300 mil",
    "el celu me salió 18 cuotas de 60 mil con la visa, de una era 900 mil",
]

# Casos aislados para distinguir cada regla de D-V1B de forma independiente (REGLAS 5)
FRASES_T1_AISLADAS = [
    # Solo verbo en pasado ("salio"), sin marca de contado en pasado
    "me salió 300 mil en 3 cuotas de 100 mil, contado 270 mil",
    # Solo marca de contado en pasado ("de contado era"), sin verbo de la lista
    "la tele en 6 cuotas de 100 mil, de contado era 520 mil",
]

# T2: consultas válidas que deben seguir disparando el detector de cuotas vs contado
FRASES_T2 = [
    (
        "la tele sale 700 mil contado o 18 cuotas de 55 mil",
        Decimal("700000"),
        18,
        Decimal("55000"),
    ),
    (
        "me conviene 500 mil de contado o 12 cuotas de 50 mil",
        Decimal("500000"),
        12,
        Decimal("50000"),
    ),
    (
        "me salió una oferta: 6 cuotas de 50 mil o 270 mil contado, qué me conviene?",
        Decimal("270000"),
        6,
        Decimal("50000"),
    ),
    (
        "está 900 mil contado o 12 cuotas de 95 mil",
        Decimal("900000"),
        12,
        Decimal("95000"),
    ),
]


@pytest.mark.parametrize("frase", FRASES_T1)
def test_t1_registro_compra_no_es_consulta(frase: str) -> None:
    """Una compra ya hecha no dispara conveniencia ni permitirse."""
    assert analizar_consulta_conveniencia(frase) is None
    assert detectar_consulta_permitirse(frase) is None


@pytest.mark.parametrize("frase", FRASES_T1_AISLADAS)
def test_t1_reglas_pasado_aisladas(frase: str) -> None:
    """Cada guardia de D-V1B bloquea por sí sola una compra ya hecha."""
    assert analizar_consulta_conveniencia(frase) is None
    assert detectar_consulta_permitirse(frase) is None


@pytest.mark.parametrize(
    "frase,precio_contado,cantidad_cuotas,valor_cuota",
    FRASES_T2,
)
def test_t2_consultas_validas_siguen_detectandose(
    frase: str,
    precio_contado: Decimal,
    cantidad_cuotas: int,
    valor_cuota: Decimal,
) -> None:
    """Las consultas reales (incluyendo las que dicen conviene) siguen dando dict."""
    res = analizar_consulta_conveniencia(frase)
    assert res is not None
    assert res["precio_contado"] == precio_contado
    assert res["moneda_contado"] == "ARS"
    assert res["cantidad_cuotas"] == cantidad_cuotas
    assert res["valor_cuota"] == valor_cuota
    assert res["moneda_cuotas"] == "ARS"
    assert res["sin_interes"] is False

# --- D-V1B2: T4 (puros), T5 y T6 (flujo de WhatsApp en SQLite) ---

import copy
import sqlite3
import uuid
from datetime import date
from unittest.mock import MagicMock
from uuid import uuid4

from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.database import Base
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import Transaccion
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.routers.whatsapp.precio_contado_lote import quitar_precio_contado_de_lote
from app.routers.whatsapp_ia import _procesar_mensaje_whatsapp_background
from app.utils.telefono import normalizar_telefono_ar

if not hasattr(PGUUID, "_compiler_dispatcher") or "sqlite" not in getattr(
    PGUUID._compiler_dispatcher, "specs", {}
):
    @compiles(PGUUID, "sqlite")
    def _compile_pguuid_sqlite_v1b(type_, compiler, **kw):
        return "CHAR(32)"

if not hasattr(JSONB, "_compiler_dispatcher") or "sqlite" not in getattr(
    JSONB._compiler_dispatcher, "specs", {}
):
    @compiles(JSONB, "sqlite")
    def _compile_jsonb_sqlite_v1b(type_, compiler, **kw):
        return "TEXT"


FRASE_T4_A = "la tele salió 600 mil en 6 cuotas con la amex, de contado era 520 mil"
FRASE_T4_C = (
    "compré una tele en 6 cuotas de 100 mil con la amex "
    "y un parlante de contado 50 mil"
)

# Copiado exactamente del campo entidades_ia de B238 de _1549.json (respuesta en lote)
ENTIDADES_B238_1549 = {
    "monto": 600000.0,
    "moneda": "ARS",
    "tipo": "egreso",
    "categoria": "Equipos",
    "descripcion": "Tele",
    "servicio": None,
    "frecuencia": None,
    "billetera": None,
    "cantidad_cuotas": 6,
    "fecha": None,
    "destinatario": None,
    "persona": None,
    "tasa_cambio": None,
    "monto_destino": None,
    "monto_comision": None,
    "confirmado": None,
    "tarjeta": "Amex Galicia •••• 2745",
    "meta": None,
    "transacciones_adicionales": [
        {
            "id": 1,
            "monto": 520000.0,
            "tipo": "egreso",
            "moneda": "ARS",
            "categoria": "Equipos",
            "descripcion": "Tele de contado",
            "fecha": None,
            "billetera": "Galicia",
            "tarjeta": None,
            "cantidad_cuotas": None,
            "resuelta": True,
            "billetera_id": "7ee59f6e-4958-47b1-895a-cc3d4593b2f5",
            "se_asumio_principal": True,
        }
    ],
}

CASOS_T4 = [
    (
        "a_principal_cuotas_adicional_contado",
        FRASE_T4_A,
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "categoria": "Equipos",
            "transacciones_adicionales": [
                {"monto": 520000, "cantidad_cuotas": None, "categoria": "Equipos"}
            ],
        },
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "categoria": "Equipos",
            "precio_contado": 520000.0,
        },
    ),
    (
        "b_principal_contado_adicional_cuotas",
        FRASE_T4_A,
        {
            "monto": 520000,
            "cantidad_cuotas": None,
            "categoria": "Equipos",
            "transacciones_adicionales": [
                {
                    "monto": 600000,
                    "cantidad_cuotas": 6,
                    "tarjeta": "amex",
                    "categoria": "Equipos",
                }
            ],
        },
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "categoria": "Equipos",
            "precio_contado": 520000.0,
        },
    ),
    (
        "c_sin_contado_en_pasado_sin_cambios",
        FRASE_T4_C,
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "transacciones_adicionales": [
                {"monto": 50000, "cantidad_cuotas": None, "billetera": "Efectivo"}
            ],
        },
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "transacciones_adicionales": [
                {"monto": 50000, "cantidad_cuotas": None, "billetera": "Efectivo"}
            ],
        },
    ),
    (
        "d_adicional_monto_distinto_sin_cambios",
        FRASE_T4_A,
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "transacciones_adicionales": [
                {"monto": 300000, "cantidad_cuotas": None}
            ],
        },
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "transacciones_adicionales": [
                {"monto": 300000, "cantidad_cuotas": None}
            ],
        },
    ),
    (
        "e_un_solo_item_cuotas_agrega_precio_contado",
        FRASE_T4_A,
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
        },
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "precio_contado": 520000.0,
        },
    ),
    (
        "f_dos_items_con_cuotas_sin_cambios",
        FRASE_T4_A,
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "transacciones_adicionales": [
                {"monto": 520000, "cantidad_cuotas": 3, "tarjeta": "visa"}
            ],
        },
        {
            "monto": 600000,
            "cantidad_cuotas": 6,
            "tarjeta": "amex",
            "transacciones_adicionales": [
                {"monto": 520000, "cantidad_cuotas": 3, "tarjeta": "visa"}
            ],
        },
    ),
]


@pytest.mark.parametrize("caso,texto,entrada,esperado", CASOS_T4)
def test_t4_quitar_precio_contado_de_lote(
    caso: str,
    texto: str,
    entrada: dict,
    esperado: dict,
) -> None:
    """Casos puros T4(a)-(f) de quitar_precio_contado_de_lote sin mutar la entrada."""
    snapshot = copy.deepcopy(entrada)
    resultado = quitar_precio_contado_de_lote(texto, entrada)
    assert resultado == esperado, f"Falló caso {caso}: {resultado!r} != {esperado!r}"
    assert resultado is not entrada
    assert entrada == snapshot


@pytest.fixture(name="entorno_wpp_v1b")
def entorno_wpp_v1b_fixture(monkeypatch):
    """Entorno SQLite aislado con usuario Galicia, Efectivo, Amex 2745 y Equipos."""
    orig_uuid_proc = sa_types.Uuid.bind_processor

    def _safe_uuid_proc(self, dialect):
        proc = orig_uuid_proc(self, dialect)
        if proc is None:
            return None

        def _process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return _process

    monkeypatch.setattr(sa_types.Uuid, "bind_processor", _safe_uuid_proc)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):
        def _sqlite_translate(val, from_chars, to_chars):
            if val is None:
                return None
            return str(val).translate(str.maketrans(from_chars, to_chars))

        dbapi_connection.create_function("translate", 3, _sqlite_translate)

    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr("app.core.database.SessionLocal", TestingSession)
    monkeypatch.setattr("app.services.salientes_wpp_service.SessionLocal", TestingSession)
    monkeypatch.setattr("app.services.rate_limit_service.SessionLocal", TestingSession)
    monkeypatch.setattr("app.routers.whatsapp_ia.SessionLocal", TestingSession)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    monkeypatch.setattr(
        "app.routers.whatsapp_ia._verificar_rate_limit_registrado",
        lambda _tel, es_medio=False: (True, None),
    )

    db: Session = TestingSession()
    try:
        telefono = "+5491155551234"
        usuario = Usuario(
            id=uuid4(),
            email="test_v1b_wpp@argentum.com",
            telefono=telefono,
            telefono_normalizado=normalizar_telefono_ar(telefono),
            telefono_verificado=True,
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
            nombre="Test",
            apellido="V1B",
        )
        db.add(usuario)
        db.flush()

        galicia = Billetera(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre="Galicia",
            moneda=Moneda.ARS,
            saldo_inicial=Decimal("1000000.00"),
            saldo_actual=Decimal("1000000.00"),
            fecha_saldo=date(2026, 9, 1),
            es_principal=True,
            es_inversion=False,
        )
        efectivo = Billetera(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre="Efectivo",
            moneda=Moneda.ARS,
            saldo_inicial=Decimal("200000.00"),
            saldo_actual=Decimal("200000.00"),
            fecha_saldo=date(2026, 9, 1),
            es_principal=False,
            es_inversion=False,
        )
        db.add_all([galicia, efectivo])
        db.flush()

        amex = TarjetaCredito(
            id=uuid4(),
            usuario_id=usuario.id,
            billetera_id=galicia.id,
            nombre="•••• 2745",
            red=RedTarjeta.AMEX,
            estado=EstadoTarjeta.ACTIVA,
            limite_credito=Decimal("2000000.00"),
            dia_cierre=25,
            dia_vencimiento=14,
            moneda=Moneda.ARS,
        )
        db.add(amex)

        cat_tec = Categoria(id=uuid4(), nombre="Tecnología", tipo=TipoCategoria.EGRESO)
        cat_otros = Categoria(id=uuid4(), nombre="Otros", tipo=TipoCategoria.EGRESO)
        db.add_all([cat_tec, cat_otros])
        db.flush()

        sub_equipos = Subcategoria(
            id=uuid4(), categoria_id=cat_tec.id, nombre="Equipos", orden=1
        )
        sub_otros = Subcategoria(
            id=uuid4(), categoria_id=cat_otros.id, nombre="Otros", orden=1
        )
        db.add_all([sub_equipos, sub_otros])
        db.commit()

        yield {
            "db": db,
            "session_factory": TestingSession,
            "usuario": usuario,
            "telefono": telefono,
            "galicia": galicia,
            "efectivo": efectivo,
            "amex": amex,
        }
    finally:
        db.close()


def _enviar_mensaje_wpp(telefono: str, texto: str, wamid: str) -> None:
    """Dispara el orquestador completo de WhatsApp para un mensaje de texto."""
    datos_mensaje = {
        "msg": {
            "id": wamid,
            "from": telefono,
            "type": "text",
            "text": {"body": texto},
        },
        "wamid": wamid,
        "from_number": telefono,
        "msg_type": "text",
        "t_inicio": 0.0,
    }
    _procesar_mensaje_whatsapp_background(datos_mensaje)


def test_t5_flujo_wpp_precio_contado_pasado_no_duplica_gasto(
    entorno_wpp_v1b, monkeypatch
) -> None:
    """T5: con B238 (_1549.json) propone 1 sola compra en 6 cuotas y al confirmar guarda precio_contado 520000 sin gasto extra."""
    mock_enviar = MagicMock(return_value=True)
    monkeypatch.setattr("app.services.whatsapp_service._enviar_registrado", mock_enviar)
    monkeypatch.setattr(
        "app.services.ai_service.procesar_mensaje",
        lambda **_kw: {
            "intent": "registrar_transaccion",
            "confianza": 0.9,
            "slot_filling": False,
            "datos_faltantes": [],
            "respuesta_usuario": "",
            "entidades": copy.deepcopy(ENTIDADES_B238_1549),
        },
    )

    telefono = entorno_wpp_v1b["telefono"]
    usuario = entorno_wpp_v1b["usuario"]

    _enviar_mensaje_wpp(telefono, FRASE_T4_A, "wamid.v1b.t5.1")
    assert mock_enviar.call_count == 1
    propuesta = mock_enviar.call_args.kwargs.get("texto", "")
    assert propuesta.startswith("6 cuotas de $100.000 en "), propuesta
    assert "con la Amex Galicia •••• 2745 ($600.000)" in propuesta, propuesta

    _enviar_mensaje_wpp(telefono, "sí", "wamid.v1b.t5.2")
    assert mock_enviar.call_count == 2

    db_verif = entorno_wpp_v1b["session_factory"]()
    try:
        grupos = db_verif.scalars(
            select(GrupoCuotas).where(GrupoCuotas.usuario_id == usuario.id)
        ).all()
        assert len(grupos) == 1
        assert grupos[0].cantidad_cuotas == 6
        assert grupos[0].precio_contado == Decimal("520000")

        txs_520 = db_verif.scalars(
            select(Transaccion).where(
                Transaccion.usuario_id == usuario.id,
                Transaccion.monto == Decimal("520000"),
            )
        ).all()
        assert len(txs_520) == 0
    finally:
        db_verif.close()


def test_t6_flujo_wpp_lote_real_tarjeta_en_cuotas(
    entorno_wpp_v1b, monkeypatch
) -> None:
    """T6: lote real con compra en cuotas + compra de contado muestra las cuotas en propuesta y confirmación sin 'en un pago'."""
    mock_enviar = MagicMock(return_value=True)
    monkeypatch.setattr("app.services.whatsapp_service._enviar_registrado", mock_enviar)
    monkeypatch.setattr(
        "app.services.ai_service.procesar_mensaje",
        lambda **_kw: {
            "intent": "registrar_transaccion",
            "confianza": 0.9,
            "slot_filling": False,
            "datos_faltantes": [],
            "respuesta_usuario": "",
            "entidades": {
                "monto": 600000,
                "moneda": "ARS",
                "tipo": "egreso",
                "categoria": "Equipos",
                "descripcion": "Tele",
                "cantidad_cuotas": 6,
                "tarjeta": "amex",
                "transacciones_adicionales": [
                    {
                        "monto": 50000,
                        "moneda": "ARS",
                        "tipo": "egreso",
                        "categoria": "Equipos",
                        "descripcion": "Parlante",
                        "billetera": "Efectivo",
                        "tarjeta": None,
                        "cantidad_cuotas": None,
                    }
                ],
            },
        },
    )

    telefono = entorno_wpp_v1b["telefono"]

    _enviar_mensaje_wpp(telefono, FRASE_T4_C, "wamid.v1b.t6.1")
    assert mock_enviar.call_count == 1
    propuesta = mock_enviar.call_args.kwargs.get("texto", "")

    _enviar_mensaje_wpp(telefono, "sí", "wamid.v1b.t6.2")
    assert mock_enviar.call_count == 2
    confirmacion = mock_enviar.call_args.kwargs.get("texto", "")

    for etiqueta, texto_msg in (("propuesta", propuesta), ("confirmacion", confirmacion)):
        lineas = texto_msg.splitlines()
        assert any(
            ln.startswith("- 6 cuotas de $100.000 en ")
            and ln.endswith("· Amex Galicia •••• 2745")
            for ln in lineas
        ), f"{etiqueta} sin renglón de cuotas esperado:\n{texto_msg}"
        assert any("$50.000" in ln for ln in lineas), (
            f"{etiqueta} sin renglón de $50.000:\n{texto_msg}"
        )
        assert all("en un pago" not in ln for ln in lineas), (
            f"{etiqueta} contiene 'en un pago':\n{texto_msg}"
        )

