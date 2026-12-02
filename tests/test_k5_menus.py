# -*- coding: utf-8 -*-
"""Pruebas K5 Parte O: menús de cuentas y tarjetas hasta 10 y 'Otra cuenta/tarjeta'."""
from __future__ import annotations

import sqlite3
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.services.dias_habiles_service
from app.models.billetera import Billetera, EstadoBilletera
from app.models.mensaje_saliente_wpp import MensajeSalienteWpp
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.routers import whatsapp_ia
from app.routers.whatsapp.resolvers_cascada import (
    _generar_menu_billeteras,
    _generar_menu_tarjetas,
)
from app.services import (
    ai_service,
    salientes_wpp_service,
    uso_ia_service,
    whatsapp_service,
)
from app.services.whatsapp_service import ResultadoMeta
from app.utils.fecha import TZ_ARGENTINA
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

HOY_TEST = date(2026, 12, 2)
TEL_TEST = "5491155550003"


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
    """Adapta SQLite en memoria y fija fecha de prueba."""
    fijar_hoy(monkeypatch, HOY_TEST)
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

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def _capturar_buzon(monkeypatch, fn_enviar):
    """Ejecuta fn_enviar dentro de buzon_de_respuesta y devuelve (texto, payload)."""
    captura: dict = {}
    with monkeypatch.context() as mp:
        mp.setattr(salientes_wpp_service, "salientes_hoy", lambda h: 0)
        mp.setattr(salientes_wpp_service, "registrar_saliente", lambda **kw: None)

        def _fake_post(payload, **kwargs):
            captura["payload"] = payload
            return ResultadoMeta(ok=True, http_status=200, wamid_meta="wamid.om")

        mp.setattr(whatsapp_service, "_post_meta", _fake_post)

        with whatsapp_service.buzon_de_respuesta(TEL_TEST):
            txt = fn_enviar()
            captura["texto"] = txt
            whatsapp_service.enviar_whatsapp(TEL_TEST, txt)
    return captura["texto"], captura["payload"]


def _crear_entorno_webhook(
    monkeypatch,
    *,
    cant_cuentas_extra: int = 0,
    cant_tarjetas: int = 0,
    ia_fn=None,
):
    """Crea base SQLite con usuario, cuentas y tarjetas para pruebas de webhook."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    from app.core.database import Base
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    SessionTest = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    db = SessionTest()
    seed_categorias(db)

    usuario = Usuario(
        id=uuid4(),
        email="k5.menus@ejemplo.com",
        auth_provider=AuthProvider.EMAIL,
        password_hash="hash_dummy",
        nombre="Test",
        apellido="Menus",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        telefono=f"+{TEL_TEST}",
        telefono_normalizado=TEL_TEST,
        telefono_verificado=True,
        onboarding_completo=True,
        email_verificado=True,
    )
    db.add(usuario)
    db.flush()

    ahora_test = datetime(2026, 12, 2, 12, 0, tzinfo=TZ_ARGENTINA)
    b_santander = Billetera(
        id=uuid4(),
        usuario_id=usuario.id,
        nombre="Santander",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        es_principal=False,
        es_efectivo=False,
        estado=EstadoBilletera.ACTIVA,
        fecha_creacion=ahora_test,
    )
    db.add(b_santander)

    b_base = b_santander
    for idx in range(1, cant_cuentas_extra + 1):
        b = Billetera(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre=f"Banco {idx:02d}",
            moneda=Moneda.ARS,
            saldo_inicial=Decimal("200000.00"),
            saldo_actual=Decimal("200000.00"),
            es_principal=(idx == 1 and cant_tarjetas > 0),
            es_efectivo=False,
            estado=EstadoBilletera.ACTIVA,
            fecha_creacion=ahora_test,
        )
        db.add(b)
        if idx == 1:
            b_base = b

    db.flush()

    for idx in range(1, cant_tarjetas + 1):
        db.add(
            TarjetaCredito(
                id=uuid4(),
                usuario_id=usuario.id,
                billetera_id=b_base.id,
                nombre=f"Visa {1000 + idx}",
                red=RedTarjeta.VISA,
                apodo=f"Card{idx:02d}",
                dia_cierre=24,
                dia_vencimiento=5,
                estado=EstadoTarjeta.ACTIVA,
            )
        )

    db.commit()
    usuario_id = usuario.id
    db.close()

    enviados: list[tuple[dict, str]] = []
    contador = {"n": 0}

    def _fake_post(payload, **kwargs):
        contador["n"] += 1
        wamid_out = f"wamid.menu.{contador['n']}"
        enviados.append((payload, wamid_out))
        return ResultadoMeta(ok=True, http_status=200, wamid_meta=wamid_out)

    def _ia_prohibida(*args, **kwargs):
        raise AssertionError("No debía llamarse a ai_service.procesar_mensaje")

    monkeypatch.setattr(whatsapp_ia, "SessionLocal", SessionTest)
    monkeypatch.setattr(salientes_wpp_service, "SessionLocal", SessionTest)
    monkeypatch.setattr(
        whatsapp_ia,
        "_buscar_usuario_por_telefono",
        lambda tel, s: s.get(Usuario, usuario_id),
    )
    monkeypatch.setattr(
        whatsapp_ia, "_verificar_rate_limit_registrado", lambda *a, **k: (True, None)
    )
    monkeypatch.setattr(
        whatsapp_ia, "agregar_recordatorio_impago", lambda *a, **k: False
    )
    monkeypatch.setattr(whatsapp_ia, "agregar_aviso_personas", lambda *a, **k: False)
    monkeypatch.setattr(whatsapp_ia, "agregar_aviso_fin_de_mes", lambda *a, **k: False)
    monkeypatch.setattr(whatsapp_ia, "marcar_leido_y_escribiendo", lambda *a, **k: True)
    monkeypatch.setattr(
        uso_ia_service, "verificar_cupo_ia", lambda *a, **k: (True, None)
    )
    monkeypatch.setattr(whatsapp_service, "_post_meta", _fake_post)
    monkeypatch.setattr(
        ai_service, "procesar_mensaje", ia_fn if ia_fn is not None else _ia_prohibida
    )
    return SessionTest, usuario_id, enviados


def _mandar_texto(texto: str) -> None:
    wamid = f"wamid.in.{uuid4().hex[:10]}"
    whatsapp_ia._procesar_mensaje_whatsapp_background(
        {
            "msg": {
                "id": wamid,
                "from": TEL_TEST,
                "type": "text",
                "text": {"body": texto},
            },
            "wamid": wamid,
            "from_number": TEL_TEST,
            "msg_type": "text",
            "t_inicio": time.perf_counter(),
        }
    )


def _mandar_otra(tipo: str, context_id: str) -> None:
    wamid = f"wamid.in.{uuid4().hex[:10]}"
    titulo = "Otra cuenta" if tipo == "cuenta" else "Otra tarjeta"
    whatsapp_ia._procesar_mensaje_whatsapp_background(
        {
            "msg": {
                "id": wamid,
                "from": TEL_TEST,
                "type": "interactive",
                "context": {"id": context_id},
                "interactive": {
                    "type": "list_reply",
                    "list_reply": {"id": f"k5|otra|{tipo}", "title": titulo},
                },
            },
            "wamid": wamid,
            "from_number": TEL_TEST,
            "msg_type": "interactive",
            "t_inicio": time.perf_counter(),
        }
    )


def test_om1_nueve_y_diez_cuentas_todas_sin_otra(monkeypatch):
    """OM.1: con 9 y con 10 cuentas salen todas en texto y en lista, sin 'Otra cuenta'."""
    for cantidad in (9, 10):
        billes = [SimpleNamespace(nombre=f"Cuenta {i:02d}") for i in range(1, cantidad + 1)]
        texto, payload = _capturar_buzon(
            monkeypatch, lambda b=billes: _generar_menu_billeteras(b)
        )
        lineas = texto.splitlines()
        assert len(lineas) == cantidad + 1
        assert payload["type"] == "interactive"
        filas = payload["interactive"]["action"]["sections"][0]["rows"]
        assert len(filas) == cantidad
        assert all(not f["id"].startswith("k5|otra|") for f in filas)


def test_om2_doce_cuentas_nueve_mas_otra_cuenta(monkeypatch):
    """OM.2: con 12 cuentas salen 9 en el texto y 9 + 'Otra cuenta' en la lista."""
    billes = [SimpleNamespace(nombre=f"Cuenta {i:02d}") for i in range(1, 13)]
    texto, payload = _capturar_buzon(
        monkeypatch, lambda: _generar_menu_billeteras(billes)
    )
    lineas = texto.splitlines()
    assert len(lineas) == 10  # encabezado + 9 opciones
    assert payload["type"] == "interactive"
    filas = payload["interactive"]["action"]["sections"][0]["rows"]
    assert len(filas) == 10
    assert filas[-1] == {"id": "k5|otra|cuenta", "title": "Otra cuenta"}


def test_om3_otra_cuenta_no_pierde_estado_y_resuelve_cuenta_11(monkeypatch):
    """OM.3: tocar 'Otra cuenta' responde el texto exacto y escribir Banco 11 completa igual."""
    # Corrida A: tocando 'Otra cuenta' y luego escribiendo 'Banco 11'
    SessionA, uid_a, env_a = _crear_entorno_webhook(
        monkeypatch, cant_cuentas_extra=12
    )
    _mandar_texto("pasé 20000 a santander")
    p_menu, wamid_menu = env_a[-1]
    assert p_menu["type"] == "interactive"
    filas = p_menu["interactive"]["action"]["sections"][0]["rows"]
    assert len(filas) == 10
    assert filas[-1] == {"id": "k5|otra|cuenta", "title": "Otra cuenta"}

    _mandar_otra("cuenta", wamid_menu)
    p_otra, wamid_otra = env_a[-1]
    assert p_otra["type"] == "text"
    assert p_otra["text"]["body"] == "Escribí el nombre de la cuenta."
    with SessionA() as db:
        fila_sal = db.execute(
            select(MensajeSalienteWpp).where(
                MensajeSalienteWpp.wamid_meta == wamid_otra
            )
        ).scalar_one()
        assert fila_sal.aviso_tipo == "ayuda"

    _mandar_texto("Banco 11")
    with SessionA() as db:
        trs_a = db.execute(
            select(TransferenciaInterna).where(
                TransferenciaInterna.usuario_id == uid_a
            )
        ).scalars().all()
        assert len(trs_a) == 1
        orig_a = db.get(Billetera, trs_a[0].billetera_origen_id)
        assert orig_a is not None and orig_a.nombre == "Banco 11"

    # Corrida B: escribiendo 'Banco 11' directo
    SessionB, uid_b, env_b = _crear_entorno_webhook(
        monkeypatch, cant_cuentas_extra=12
    )
    _mandar_texto("pasé 20000 a santander")
    _mandar_texto("Banco 11")
    with SessionB() as db:
        trs_b = db.execute(
            select(TransferenciaInterna).where(
                TransferenciaInterna.usuario_id == uid_b
            )
        ).scalars().all()
        assert len(trs_b) == 1
        orig_b = db.get(Billetera, trs_b[0].billetera_origen_id)
        assert orig_b is not None and orig_b.nombre == "Banco 11"
    assert env_a[-1][0] == env_b[-1][0]


def test_om4_doce_tarjetas_otra_tarjeta_y_tarjeta_11(monkeypatch):
    """OM.4: con 12 tarjetas salen 9 + 'Otra tarjeta'; tocar y escribir 1011 resuelve la 11."""
    tarjetas_dummy = [
        SimpleNamespace(nombre=f"Visa {1000 + i}", red="visa", billetera=None, apodo=None)
        for i in range(1, 13)
    ]
    txt_t, p_t = _capturar_buzon(
        monkeypatch, lambda: _generar_menu_tarjetas(tarjetas_dummy)
    )
    assert len(txt_t.splitlines()) == 10  # encabezado + 9 tarjetas
    assert p_t["interactive"]["action"]["sections"][0]["rows"][-1] == {
        "id": "k5|otra|tarjeta",
        "title": "Otra tarjeta",
    }

    def _ia_credito(*args, **kwargs):
        return {
            "intent": "registrar_transaccion",
            "confianza": 0.95,
            "entidades": {
                "tipo": "egreso",
                "monto": 30000,
                "moneda": "ARS",
                "categoria": "Indumentaria > Ropa",
                "descripcion": "Campera",
                "metodo_pago": "credito",
                "cantidad_cuotas": 3,
                "cuota_monto_tipo": "total",
            },
            "respuesta_usuario": "",
        }

    # Corrida A: tocando 'Otra tarjeta' y luego escribiendo '1011'
    SessionA, _, env_a = _crear_entorno_webhook(
        monkeypatch, cant_cuentas_extra=1, cant_tarjetas=12, ia_fn=_ia_credito
    )
    _mandar_texto("compré campera 30000 total en 3 cuotas con tarjeta")
    p_menu, wamid_menu = env_a[-1]
    assert p_menu["type"] == "interactive"
    assert p_menu["interactive"]["action"]["button"] == "Elegir tarjeta"
    filas = p_menu["interactive"]["action"]["sections"][0]["rows"]
    assert len(filas) == 10
    assert filas[-1] == {"id": "k5|otra|tarjeta", "title": "Otra tarjeta"}

    _mandar_otra("tarjeta", wamid_menu)
    p_otra, wamid_otra = env_a[-1]
    assert p_otra["type"] == "text"
    assert p_otra["text"]["body"] == "Escribí el nombre de la tarjeta."
    with SessionA() as db:
        fila_sal = db.execute(
            select(MensajeSalienteWpp).where(
                MensajeSalienteWpp.wamid_meta == wamid_otra
            )
        ).scalar_one()
        assert fila_sal.aviso_tipo == "ayuda"

    _mandar_texto("Card11")
    p_prop_a, _ = env_a[-1]
    assert p_prop_a["type"] == "interactive"
    assert "1011" in p_prop_a["interactive"]["body"]["text"]

    # Corrida B: escribiendo 'Card11' directo
    _, _, env_b = _crear_entorno_webhook(
        monkeypatch, cant_cuentas_extra=1, cant_tarjetas=12, ia_fn=_ia_credito
    )
    _mandar_texto("compré campera 30000 total en 3 cuotas con tarjeta")
    _mandar_texto("Card11")
    p_prop_b, _ = env_b[-1]
    assert p_prop_a == p_prop_b
