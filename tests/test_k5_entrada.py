# -*- coding: utf-8 -*-
"""Pruebas K5 Parte E: tocar un botón o lista produce lo mismo que escribir."""
from __future__ import annotations

import sqlite3
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.billetera import Billetera, EstadoBilletera
from app.models.conversacion_wpp import ConversacionWpp
from app.models.mensaje_saliente_wpp import MensajeSalienteWpp
from app.models.transaccion import Transaccion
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
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion
from app.routers.whatsapp.etapa_entrada import procesar_entrada_medios_y_texto
from app.routers.whatsapp.interactivos_entrada import (
    MSG_BOTON_ANTERIOR,
    traducir_id_a_texto,
)
from app.services import ai_service, salientes_wpp_service, whatsapp_service
from app.services.whatsapp_service import ResultadoMeta
from app.utils.fecha import TZ_ARGENTINA
from app.utils.texto import normalizar_texto
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

HOY_TEST = date(2026, 12, 2)
TEL_TEST = "5491155550001"


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
    """Adapta SQLite en memoria y fija la fecha del reloj de prueba."""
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

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def _crear_entorno(monkeypatch, *, con_cuentas_extra: bool = False):
    """Crea base SQLite en memoria con usuario, billeteras y parches del webhook."""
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
        email="k5.entrada@ejemplo.com",
        auth_provider=AuthProvider.EMAIL,
        password_hash="hash_dummy",
        nombre="Test",
        apellido="K5",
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
    cuentas = [
        ("Galicia", Moneda.ARS, Decimal("500000.00"), True, False),
        ("Santander", Moneda.ARS, Decimal("200000.00"), False, False),
        ("Efectivo Pesos", Moneda.ARS, Decimal("100000.00"), False, True),
        ("Mercado Pago", Moneda.ARS, Decimal("150000.00"), False, False),
        ("Dólares", Moneda.USD, Decimal("500.00"), False, False),
    ]
    if con_cuentas_extra:
        cuentas.append(("Brubank", Moneda.ARS, Decimal("120000.00"), False, False))

    for nombre, mon, saldo, ppal, ef in cuentas:
        db.add(
            Billetera(
                id=uuid4(),
                usuario_id=usuario.id,
                nombre=nombre,
                moneda=mon,
                saldo_inicial=saldo,
                saldo_actual=saldo,
                es_principal=ppal,
                es_efectivo=ef,
                estado=EstadoBilletera.ACTIVA,
                fecha_creacion=ahora_test,
            )
        )
    db.commit()
    usuario_id = usuario.id
    db.close()

    enviados: list[tuple[dict, str]] = []
    contador = {"n": 0}

    def _fake_post(payload, **kwargs):
        contador["n"] += 1
        wamid_out = f"wamid.meta.{contador['n']}"
        enviados.append((payload, wamid_out))
        return ResultadoMeta(ok=True, http_status=200, wamid_meta=wamid_out)

    def _ia_prohibida(*args, **kwargs):
        raise AssertionError("No debía llamarse a ai_service.procesar_mensaje")

    def _buscar_u(tel, sesion):
        return sesion.get(Usuario, usuario_id)

    monkeypatch.setattr(whatsapp_ia, "SessionLocal", SessionTest)
    monkeypatch.setattr(salientes_wpp_service, "SessionLocal", SessionTest)
    monkeypatch.setattr(whatsapp_ia, "_buscar_usuario_por_telefono", _buscar_u)
    monkeypatch.setattr(
        whatsapp_ia, "_verificar_rate_limit_registrado", lambda *a, **k: (True, None)
    )
    monkeypatch.setattr(
        whatsapp_ia, "agregar_recordatorio_impago", lambda *a, **k: False
    )
    monkeypatch.setattr(whatsapp_ia, "agregar_aviso_personas", lambda *a, **k: False)
    monkeypatch.setattr(whatsapp_ia, "agregar_aviso_fin_de_mes", lambda *a, **k: False)
    monkeypatch.setattr(whatsapp_ia, "marcar_leido_y_escribiendo", lambda *a, **k: True)
    monkeypatch.setattr(whatsapp_service, "_post_meta", _fake_post)
    monkeypatch.setattr(ai_service, "procesar_mensaje", _ia_prohibida)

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


def _mandar_interactivo(
    *,
    tipo: str,
    item_id: str | None = None,
    title: str | None = None,
    context_id: str | None = None,
    vacio: bool = False,
) -> None:
    wamid = f"wamid.in.{uuid4().hex[:10]}"
    if vacio:
        inter = {}
    elif tipo == "button_reply":
        inter = {
            "type": "button_reply",
            "button_reply": {
                k: v
                for k, v in (("id", item_id), ("title", title))
                if v is not None
            },
        }
    else:
        inter = {
            "type": "list_reply",
            "list_reply": {
                k: v
                for k, v in (("id", item_id), ("title", title))
                if v is not None
            },
        }
    msg: dict = {
        "id": wamid,
        "from": TEL_TEST,
        "type": "interactive",
        "interactive": inter,
    }
    if context_id is not None:
        msg["context"] = {"id": context_id}
    whatsapp_ia._procesar_mensaje_whatsapp_background(
        {
            "msg": msg,
            "wamid": wamid,
            "from_number": TEL_TEST,
            "msg_type": "interactive",
            "t_inicio": time.perf_counter(),
        }
    )


def _saldos_por_nombre(SessionTest, usuario_id) -> dict[str, Decimal]:
    with SessionTest() as db:
        filas = db.execute(
            select(Billetera).where(Billetera.usuario_id == usuario_id)
        ).scalars().all()
        return {b.nombre: Decimal(str(b.saldo_actual)) for b in filas}


def _transferencias_resumen(SessionTest, usuario_id) -> list[tuple]:
    with SessionTest() as db:
        billes = {
            b.id: b.nombre
            for b in db.execute(
                select(Billetera).where(Billetera.usuario_id == usuario_id)
            ).scalars().all()
        }
        trs = db.execute(
            select(TransferenciaInterna)
            .where(TransferenciaInterna.usuario_id == usuario_id)
            .order_by(TransferenciaInterna.fecha, TransferenciaInterna.monto)
        ).scalars().all()
        return [
            (
                billes.get(t.billetera_origen_id),
                billes.get(t.billetera_destino_id),
                Decimal(str(t.monto)),
                Decimal(str(t.monto_destino)) if t.monto_destino else None,
            )
            for t in trs
        ]


def test_eb1_equivalencias_y_detectores_reales(monkeypatch):
    """EB.1: cada equivalencia produce el mismo texto que escribir y la aceptan los detectores."""
    casos = [
        ("k5|si", "Sí", "sí"),
        ("k5|no", "No", "no"),
        ("k5|op|2", "Galicia", "2"),
        ("k5|total", "El total", "el total"),
        ("k5|cuota", "Cada cuota", "cada cuota"),
    ]
    for item_id, title, esperado in casos:
        assert traducir_id_a_texto(item_id, title) == esperado
        ctx_inter = ContextoMensaje(
            datos_mensaje={},
            msg={
                "type": "interactive",
                "interactive": {
                    "type": "button_reply",
                    "button_reply": {"id": item_id, "title": title},
                },
            },
            wamid="w1",
            from_number=TEL_TEST,
            msg_type="interactive",
            t_inicio=0.0,
            db=None,  # type: ignore[arg-type]
        )
        ctx_txt = ContextoMensaje(
            datos_mensaje={},
            msg={"type": "text", "text": {"body": esperado}},
            wamid="w2",
            from_number=TEL_TEST,
            msg_type="text",
            t_inicio=0.0,
            db=None,  # type: ignore[arg-type]
        )
        procesar_entrada_medios_y_texto(ctx_inter)
        procesar_entrada_medios_y_texto(ctx_txt)
        assert ctx_inter.mensaje_texto == ctx_txt.mensaje_texto == esperado
        assert ctx_inter.msg_type == "text"

    # Detectores reales del bot
    assert _es_confirmacion("sí") is True
    assert _es_cancelacion("no") is True
    norm_total = normalizar_texto("el total")
    norm_cuota = normalizar_texto("cada cuota")
    assert any(
        w in norm_total
        for w in ["total", "el total", "en total", "es el total", "los dos", "todo"]
    )
    assert any(
        w in norm_cuota
        for w in [
            "cuota",
            "cada cuota",
            "por cuota",
            "cada una",
            "de cada cuota",
            "por mes",
            "cada mes",
        ]
    )


def test_eb2_tocar_lista_cuentas_igual_a_escribir_2(monkeypatch):
    """EB.2: transferencia con lista 'Elegir cuenta', tocar renglón 2 == escribir '2'."""
    # Corrida A: tocando list_reply k5|op|2
    SessionA, uid_a, env_a = _crear_entorno(monkeypatch, con_cuentas_extra=True)
    _mandar_texto("pasé 20000 a santander")
    assert len(env_a) == 1
    payload_menu, wamid_menu = env_a[-1]
    assert payload_menu["type"] == "interactive"
    assert payload_menu["interactive"]["type"] == "list"
    assert payload_menu["interactive"]["action"]["button"] == "Elegir cuenta"

    _mandar_interactivo(
        tipo="list_reply",
        item_id="k5|op|2",
        title="Opción 2",
        context_id=wamid_menu,
    )
    saldos_a = _saldos_por_nombre(SessionA, uid_a)
    trs_a = _transferencias_resumen(SessionA, uid_a)
    assert len(trs_a) == 1

    # Corrida B: escribiendo "2"
    SessionB, uid_b, env_b = _crear_entorno(monkeypatch, con_cuentas_extra=True)
    _mandar_texto("pasé 20000 a santander")
    _mandar_texto("2")
    saldos_b = _saldos_por_nombre(SessionB, uid_b)
    trs_b = _transferencias_resumen(SessionB, uid_b)

    assert trs_a == trs_b
    assert saldos_a == saldos_b
    assert env_a[-1][0] == env_b[-1][0]


def test_eb3_tocar_si_y_no_en_compra_dolares(monkeypatch):
    """EB.3: compra de dólares -> botones Sí/No; tocar Sí == 'sí', tocar No == 'no'."""
    # Sí tocado vs escrito
    SessionSi1, uid_si1, env_si1 = _crear_entorno(monkeypatch)
    _mandar_texto("compré 100 dólares a 1500")
    p_prop, wamid_prop = env_si1[-1]
    assert p_prop["type"] == "interactive"
    assert p_prop["interactive"]["type"] == "button"
    assert [
        b["reply"]["title"] for b in p_prop["interactive"]["action"]["buttons"]
    ] == ["Sí", "No"]

    _mandar_interactivo(
        tipo="button_reply", item_id="k5|si", title="Sí", context_id=wamid_prop
    )
    trs_si1 = _transferencias_resumen(SessionSi1, uid_si1)
    saldos_si1 = _saldos_por_nombre(SessionSi1, uid_si1)
    assert len(trs_si1) == 1

    SessionSi2, uid_si2, env_si2 = _crear_entorno(monkeypatch)
    _mandar_texto("compré 100 dólares a 1500")
    _mandar_texto("sí")
    assert trs_si1 == _transferencias_resumen(SessionSi2, uid_si2)
    assert saldos_si1 == _saldos_por_nombre(SessionSi2, uid_si2)
    assert env_si1[-1][0] == env_si2[-1][0]

    # No tocado vs escrito
    SessionNo1, uid_no1, env_no1 = _crear_entorno(monkeypatch)
    _mandar_texto("compré 100 dólares a 1500")
    _, wamid_prop_no = env_no1[-1]
    _mandar_interactivo(
        tipo="button_reply", item_id="k5|no", title="No", context_id=wamid_prop_no
    )

    SessionNo2, uid_no2, env_no2 = _crear_entorno(monkeypatch)
    _mandar_texto("compré 100 dólares a 1500")
    _mandar_texto("no")

    assert _transferencias_resumen(SessionNo1, uid_no1) == []
    assert _transferencias_resumen(SessionNo2, uid_no2) == []
    assert _saldos_por_nombre(SessionNo1, uid_no1) == _saldos_por_nombre(
        SessionNo2, uid_no2
    )
    assert env_no1[-1][0] == env_no2[-1][0]


def test_eb4_boton_de_mensaje_anterior_rechazado_y_ayuda_vieja_aceptada(monkeypatch):
    """EB.4: botón viejo se rechaza sin tocar nada; renglón de ayuda viejo sí se atiende."""
    SessionTest, uid, enviados = _crear_entorno(monkeypatch)
    _mandar_texto("compré 100 dólares a 1500")
    _, wamid_prop = enviados[-1]

    with SessionTest() as db:
        prop_antes = db.execute(
            select(ConversacionWpp)
            .where(
                ConversacionWpp.usuario_id == uid,
                ConversacionWpp.intent_detectado == "transferir_fondos",
            )
            .order_by(ConversacionWpp.fecha.desc())
        ).scalars().first()
        assert prop_antes is not None
        prop_id = prop_antes.id
        accion_antes = prop_antes.accion_ejecutada
        entidades_antes = dict(prop_antes.entidades or {})

    # Usuario manda otro mensaje que el bot contesta con wamid_meta nuevo
    _mandar_texto("quiero pagar el resumen de la tarjeta")
    _, wamid_otro = enviados[-1]
    assert wamid_otro != wamid_prop

    # Tocar el Sí viejo (context.id del primer mensaje)
    _mandar_interactivo(
        tipo="button_reply", item_id="k5|si", title="Sí", context_id=wamid_prop
    )
    p_rechazo, _ = enviados[-1]
    assert p_rechazo["type"] == "text"
    assert p_rechazo["text"]["body"] == MSG_BOTON_ANTERIOR

    with SessionTest() as db:
        assert (
            db.execute(
                select(Transaccion).where(Transaccion.usuario_id == uid)
            ).scalars().all()
            == []
        )
        assert (
            db.execute(
                select(TransferenciaInterna).where(
                    TransferenciaInterna.usuario_id == uid
                )
            ).scalars().all()
            == []
        )
        prop_despues = db.get(ConversacionWpp, prop_id)
        assert prop_despues is not None
        assert prop_despues.accion_ejecutada == accion_antes
        assert dict(prop_despues.entidades or {}) == entidades_antes

    # Un renglón de ayuda viejo (context.id viejo) SÍ se atiende
    _mandar_interactivo(
        tipo="list_reply",
        item_id="k5|ayuda|gasto",
        title="Anotar un gasto",
        context_id=wamid_prop,
    )
    p_ayuda, _ = enviados[-1]
    assert p_ayuda["type"] == "text"
    assert "_gasté 5000 en el kiosco_" in p_ayuda["text"]["body"]


def test_eb5_ayuda_y_aviso_boton_viejo_no_cuentan_como_ultima(monkeypatch):
    """EB.5: tras '?' con propuesta pendiente, tocar Sí de la propuesta sigue funcionando."""
    SessionTest, uid, enviados = _crear_entorno(monkeypatch)
    _mandar_texto("compré 100 dólares a 1500")
    _, wamid_prop = enviados[-1]

    # Pedir ayuda con "?"
    _mandar_texto("?")
    p_ayuda, wamid_ayuda = enviados[-1]
    assert p_ayuda["type"] == "interactive"
    assert p_ayuda["interactive"]["type"] == "list"
    assert wamid_ayuda != wamid_prop

    # Verificar que en mensajes_salientes_wpp la ayuda tiene aviso_tipo="ayuda"
    with SessionTest() as db:
        fila_ayuda = db.execute(
            select(MensajeSalienteWpp).where(
                MensajeSalienteWpp.wamid_meta == wamid_ayuda
            )
        ).scalar_one()
        assert fila_ayuda.aviso_tipo == "ayuda"

    # Ahora tocar el Sí de la propuesta original -> debe funcionar y anotar la compra
    _mandar_interactivo(
        tipo="button_reply", item_id="k5|si", title="Sí", context_id=wamid_prop
    )
    assert len(_transferencias_resumen(SessionTest, uid)) == 1
    assert enviados[-1][0]["type"] == "text"
    assert "Compraste US$100" in enviados[-1][0]["text"]["body"]


def test_eb6_id_desconocido_usa_title_e_interactivo_vacio_no_entendi(monkeypatch):
    """EB.6: id 'xx|1' con title 'Galicia' == escribir; interactive vacío -> No entendí."""
    # Corrida A: id desconocido "xx|1" con title "Galicia"
    SessionA, uid_a, env_a = _crear_entorno(monkeypatch, con_cuentas_extra=True)
    _mandar_texto("pasé 20000 a santander")
    _mandar_interactivo(tipo="button_reply", item_id="xx|1", title="Galicia")
    trs_a = _transferencias_resumen(SessionA, uid_a)
    assert len(trs_a) == 1

    # Corrida B: escribiendo "Galicia"
    SessionB, uid_b, env_b = _crear_entorno(monkeypatch, con_cuentas_extra=True)
    _mandar_texto("pasé 20000 a santander")
    _mandar_texto("Galicia")
    assert trs_a == _transferencias_resumen(SessionB, uid_b)
    assert _saldos_por_nombre(SessionA, uid_a) == _saldos_por_nombre(SessionB, uid_b)

    # Interactive vacío -> "No te entendí..."
    _mandar_interactivo(tipo="button_reply", vacio=True)
    p_vacio, _ = env_b[-1]
    assert p_vacio["type"] == "interactive"
    assert (
        p_vacio["interactive"]["body"]["text"]
        == "No te entendí. Probá así: _gasté 5000 en el kiosco_ o _cuánta plata tengo_."
    )
