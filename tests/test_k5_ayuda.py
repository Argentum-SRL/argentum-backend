# -*- coding: utf-8 -*-
"""Pruebas K5 Parte Y: ayuda ('?', 'ayuda'), ejemplos, saludo y 'No te entendí'."""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.billetera import Billetera, EstadoBilletera
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.mensaje_saliente_wpp import MensajeSalienteWpp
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
from app.routers.whatsapp.ayuda_wpp import EJEMPLOS_AYUDA, TEXTO_MENU_AYUDA
from app.routers.whatsapp.deudas_texto_wpp import leer_pedido
from app.services import (
    ai_service,
    salientes_wpp_service,
    uso_ia_service,
    whatsapp_service,
)
from app.services.whatsapp_service import ResultadoMeta
from app.services.wpp_interactivos import FUNCIONES_AYUDA
from app.utils.fecha import TZ_ARGENTINA
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

HOY_TEST = date(2026, 12, 2)
TEL_TEST = "5491155550002"

LISTA_AYUDA_ESPERADA = {
    "type": "list",
    "body": {"text": "Esto es lo que puedo hacer. Tocá una y te muestro un ejemplo."},
    "action": {
        "button": "Ver funciones",
        "sections": [
            {
                "title": "Funciones",
                "rows": [
                    {
                        "id": "k5|ayuda|anotar",
                        "title": "Gastos e ingresos",
                        "description": "En pesos o en dólares",
                    },
                    {
                        "id": "k5|ayuda|tarjeta",
                        "title": "Compra con tarjeta",
                        "description": "En un pago o en cuotas",
                    },
                    {
                        "id": "k5|ayuda|pasar",
                        "title": "Pasar entre cuentas",
                        "description": "Entre tus cuentas, cajero o compra de dólares",
                    },
                    {
                        "id": "k5|ayuda|fotos",
                        "title": "Fotos, audios y PDF",
                        "description": "Tickets, facturas y audios",
                    },
                    {
                        "id": "k5|ayuda|borrar",
                        "title": "Borrar o corregir",
                        "description": "Lo último que anotaste",
                    },
                    {
                        "id": "k5|ayuda|permitir",
                        "title": "¿Me lo puedo permitir?",
                        "description": "También si conviene en cuotas o contado",
                    },
                    {
                        "id": "k5|ayuda|plata",
                        "title": "Cuánta plata tengo",
                        "description": "Saldo, gastos del mes y fin de mes",
                    },
                    {
                        "id": "k5|ayuda|suscripciones",
                        "title": "Suscripciones",
                        "description": "Altas, bajas y aumentos",
                    },
                    {
                        "id": "k5|ayuda|metas",
                        "title": "Metas",
                        "description": "Lo que guardás para algo",
                    },
                    {
                        "id": "k5|ayuda|deudas",
                        "title": "Deudas y préstamos",
                        "description": "Lo que debés, lo que te deben y dividir un gasto",
                    },
                ],
            }
        ],
    },
}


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


def _crear_entorno(monkeypatch, ia_fn=None):
    """Crea base SQLite con usuario, billeteras y parches del webhook."""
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
        email="k5.ayuda@ejemplo.com",
        auth_provider=AuthProvider.EMAIL,
        password_hash="hash_dummy",
        nombre="Test",
        apellido="Ayuda",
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
    db.add(
        Billetera(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre="Galicia",
            moneda=Moneda.ARS,
            saldo_inicial=Decimal("500000.00"),
            saldo_actual=Decimal("500000.00"),
            es_principal=True,
            es_efectivo=False,
            estado=EstadoBilletera.ACTIVA,
            fecha_creacion=ahora_test,
        )
    )
    db.add(
        Billetera(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre="Dólares",
            moneda=Moneda.USD,
            saldo_inicial=Decimal("200.00"),
            saldo_actual=Decimal("200.00"),
            es_principal=False,
            es_efectivo=False,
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
        wamid_out = f"wamid.ayuda.{contador['n']}"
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


def _mandar_toque_ayuda(clave: str) -> None:
    wamid = f"wamid.in.{uuid4().hex[:10]}"
    whatsapp_ia._procesar_mensaje_whatsapp_background(
        {
            "msg": {
                "id": wamid,
                "from": TEL_TEST,
                "type": "interactive",
                "interactive": {
                    "type": "list_reply",
                    "list_reply": {"id": f"k5|ayuda|{clave}", "title": clave},
                },
            },
            "wamid": wamid,
            "from_number": TEL_TEST,
            "msg_type": "interactive",
            "t_inicio": time.perf_counter(),
        }
    )


def test_ya1_palabras_ayuda_y_exclusiones(monkeypatch):
    """YA.1: cada palabra de Y-1 abre la lista exacta sin IA; otras frases no la abren."""
    _, _, enviados = _crear_entorno(monkeypatch)
    palabras = [
        "?",
        "??",
        "ayuda",
        "help",
        "menu",
        "menú",
        "que podes hacer",
        "qué podés hacer",
        "que haces",
        "qué hacés",
        "como funciona",
        "cómo funciona",
        "comandos",
        "opciones",
    ]
    for palabra in palabras:
        _mandar_texto(palabra)
        payload, _ = enviados[-1]
        assert payload["type"] == "interactive", f"Falló para {palabra!r}"
        assert payload["interactive"] == LISTA_AYUDA_ESPERADA, (
            f"Lista distinta para {palabra!r}"
        )

    # Frases que NO deben abrir el menú de ayuda (pasan al flujo normal / IA)
    llamadas_ia: list[str] = []

    def _ia_espia(mensaje, *args, **kwargs):
        llamadas_ia.append(mensaje)
        return {
            "intent": "desconocido",
            "confianza": 0.2,
            "entidades": {},
            "respuesta_usuario": "",
        }

    _, _, env_no = _crear_entorno(monkeypatch, ia_fn=_ia_espia)
    for frase in ("ayuda!", "necesito ayuda con el gasto"):
        _mandar_texto(frase)
        p_out, _ = env_no[-1]
        assert p_out["interactive"]["body"]["text"] != TEXTO_MENU_AYUDA
    assert llamadas_ia == ["ayuda!", "necesito ayuda con el gasto"]


def test_ya2_ayuda_no_toca_propuesta_pendiente(monkeypatch):
    """YA.2: tras 'ayuda' con propuesta pendiente, responder 'sí' anota la compra."""
    SessionTest, uid, enviados = _crear_entorno(monkeypatch)
    _mandar_texto("compré 100 dólares a 1500")
    assert enviados[-1][0]["type"] == "interactive"

    _mandar_texto("ayuda")
    assert enviados[-1][0]["interactive"] == LISTA_AYUDA_ESPERADA

    _mandar_texto("sí")
    with SessionTest() as db:
        trs = db.execute(
            select(TransferenciaInterna).where(
                TransferenciaInterna.usuario_id == uid
            )
        ).scalars().all()
        assert len(trs) == 1
    assert "Compraste US$100" in enviados[-1][0]["text"]["body"]


def test_ya3_cada_renglon_ayuda_devuelve_ejemplo_exacto_y_aviso_tipo(monkeypatch):
    """YA.3: cada renglón k5|ayuda|<clave> responde el texto exacto y guarda aviso_tipo='ayuda'."""
    esperados = {
        "anotar": (
            "Escribime el gasto como lo dirías: _gasté 5000 en el kiosco_ "
            "o _cena 60 dólares_.\n"
            "Y lo que entró: _cobré el sueldo, 850 mil_."
        ),
        "deudas": (
            "Contame qué prestaste o te prestaron: _le presté 50 lucas a Juan_.\n"
            "Preguntame _cuánto debo_ o _quién me debe_.\n"
            "Y dividí un gasto: _dividí la cena con Juan y Ana_."
        ),
        # Los dos de la lista anterior (T9): los botones ya mandados siguen contestando
        "gasto": (
            "Escribime el gasto como lo dirías: _gasté 5000 en el kiosco_ "
            "o _cena 60 dólares_."
        ),
        "ingreso": "Contame qué entró: _cobré el sueldo, 850 mil_.",
        "tarjeta": (
            "Decime las cuotas: _compré una tele en 12 cuotas de 80000_.\n"
            "Si no me decís la tarjeta, te pregunto con cuál fue."
        ),
        "pasar": (
            "Decime de qué cuenta a cuál: "
            "_pasé 20 lucas de galicia a santander_."
        ),
        "fotos": (
            "Mandame la foto de un ticket o de una factura, el PDF, "
            "o un audio con el gasto."
        ),
        "borrar": (
            "Apenas anoto algo, escribí _borrá eso_ o corregilo con _eran 3000_."
        ),
        "permitir": (
            "Preguntame _¿me da para una tele de 300 mil?_\n"
            "O comparalo: _conviene 300 mil contado o 3 sin interés_."
        ),
        "plata": "Preguntame _cuánta plata tengo_ o _¿llego a fin de mes?_",
        "suscripciones": (
            "Avisame cuando te suscribís: "
            "_me suscribí a Disney+ por 9000 por mes_.\n"
            "Y cuando la das de baja: _cancelé netflix_."
        ),
        "metas": (
            "Contame cuánto guardaste: _aporté 20 lucas a la meta de bariloche_."
        ),
    }

    SessionTest, _, enviados = _crear_entorno(monkeypatch)
    for clave, texto_esp in esperados.items():
        _mandar_toque_ayuda(clave)
        payload, wamid_out = enviados[-1]
        assert payload["type"] == "text", f"Renglón {clave} debe salir como texto"
        assert payload["text"]["body"] == texto_esp
        with SessionTest() as db:
            fila = db.execute(
                select(MensajeSalienteWpp).where(
                    MensajeSalienteWpp.wamid_meta == wamid_out
                )
            ).scalar_one()
            assert fila.aviso_tipo == "ayuda"


def test_ya4_ejemplos_ayuda_provienen_de_frases_o_bot():
    """YA.4: todo ejemplo en cursiva de Y-3 existe en frases_bot.json o en el bot."""
    raiz = Path(__file__).resolve().parents[1]
    frases_json = json.loads(
        (raiz / "scripts" / "evaluacion" / "frases_bot.json").read_text(
            encoding="utf-8"
        )
    )
    frases_validas: set[str] = set()
    for item in frases_json.get("frases", []):
        for msg in item.get("mensajes", []):
            if isinstance(msg, str):
                limpio = msg.strip()
                frases_validas.add(limpio)
                frases_validas.add(limpio.strip("¿?"))

    # Ejemplos que el bot ya manda por ejemplo_wpp o en cursiva (excluyendo ayuda_wpp.py)
    rx_ej = re.compile(r'ejemplo_wpp\(\s*["\']([^"\']+)["\']\s*\)')
    rx_cur = re.compile(r"_([^_\n]+)_")
    ejemplos_bot: set[str] = set()
    for p in (raiz / "app" / "routers" / "whatsapp").glob("*.py"):
        if p.name == "ayuda_wpp.py":
            continue
        contenido = p.read_text(encoding="utf-8")
        for m in rx_ej.finditer(contenido):
            ejemplos_bot.add(m.group(1).strip())
        for m in rx_cur.finditer(contenido):
            ejemplos_bot.add(m.group(1).strip())

    rx_cursiva = re.compile(r"_([^_\n]+)_")
    for clave, texto in EJEMPLOS_AYUDA.items():
        for ej in rx_cursiva.findall(texto):
            sin_signos = ej.strip("¿?")
            assert (
                ej in frases_validas
                or sin_signos in frases_validas
                or ej in ejemplos_bot
                or sin_signos in ejemplos_bot
                or leer_pedido(ej, HOY_TEST) is not None  # deudas (7.1): el bot lo lee sin IA
            ), f"Ejemplo {ej!r} de '{clave}' no está en frases_bot.json ni en el bot"


def test_ya4b_la_lista_y_los_ejemplos_van_juntos():
    """YA.4b: la lista tiene 10 renglones (el tope de WhatsApp) y cada uno tiene su ejemplo."""
    claves = [clave for clave, _t, _d in FUNCIONES_AYUDA]
    assert len(claves) == len(set(claves)) == 10
    assert set(EJEMPLOS_AYUDA) - set(claves) == {"gasto", "ingreso"}
    assert set(claves) <= set(EJEMPLOS_AYUDA)
    assert all(len(t) <= 24 and len(d) <= 72 for _c, t, d in FUNCIONES_AYUDA)


def test_ya5_saludo_sin_y_con_operacion_a_medias(monkeypatch):
    """YA.5: 'hola' sin nada -> lista 'Ver funciones'; con gasto a medias -> texto sin lista."""
    SessionTest, uid, enviados = _crear_entorno(monkeypatch)
    _mandar_texto("hola")
    p_libre, _ = enviados[-1]
    assert p_libre["type"] == "interactive"
    assert p_libre["interactive"]["type"] == "list"
    assert p_libre["interactive"]["action"]["button"] == "Ver funciones"
    assert (
        p_libre["interactive"]["body"]["text"]
        == "¡Hola! Mandame un gasto, como _gasté 5000 en el kiosco_, "
        "o preguntá _cuánta plata tengo_."
    )

    # Con operación a medias (slot filling activo con monto)
    with SessionTest() as db:
        db.add(
            ConversacionWpp(
                usuario_id=uid,
                wamid="wamid.sf.1",
                mensaje_usuario="gasté 5000 en kiosco",
                tipo_mensaje=TipoMensajeWpp.TEXTO,
                mensaje_bot="¿De qué cuenta salió?",
                intent_detectado="registrar_transaccion",
                entidades={"monto": 5000, "categoria": "Alimentación > Kiosco"},
                accion_ejecutada=None,
                confianza=Decimal("1.000"),
                slot_filling_activo=True,
                slot_filling_estado={
                    "monto": 5000,
                    "categoria": "Alimentación > Kiosco",
                    "moneda": "ARS",
                    "datos_faltantes": ["billetera_origen"],
                },
            )
        )
        db.commit()

    _mandar_texto("hola")
    p_medias, _ = enviados[-1]
    assert p_medias["type"] == "text"
    assert "Quedó a medias anotar $5.000 en Kiosco." in p_medias["text"]["body"]


def test_ya6_no_te_entendi_en_ambos_lugares_lleva_lista_ayuda(monkeypatch):
    """YA.6: etapa_entrada (texto vacío) y etapa_ia (desconocido) mandan lista 'Ver funciones'."""
    esperado_cuerpo = (
        "No te entendí. Probá así: _gasté 5000 en el kiosco_ o _cuánta plata tengo_."
    )

    # Lugar 1: etapa_entrada.py (texto vacío)
    _, _, env1 = _crear_entorno(monkeypatch)
    _mandar_texto("   ")
    p1, _ = env1[-1]
    assert p1["type"] == "interactive"
    assert p1["interactive"]["type"] == "list"
    assert p1["interactive"]["action"]["button"] == "Ver funciones"
    assert p1["interactive"]["body"]["text"] == esperado_cuerpo

    # Lugar 2: etapa_ia.py (intent desconocido / baja confianza)
    def _ia_desconocido(*args, **kwargs):
        return {
            "intent": "desconocido",
            "confianza": 0.25,
            "entidades": {},
            "respuesta_usuario": "No entendí nada",
        }

    _, _, env2 = _crear_entorno(monkeypatch, ia_fn=_ia_desconocido)
    _mandar_texto("blabla xyz sin sentido")
    p2, _ = env2[-1]
    assert p2["type"] == "interactive"
    assert p2["interactive"]["type"] == "list"
    assert p2["interactive"]["action"]["button"] == "Ver funciones"
    assert p2["interactive"]["body"]["text"] == esperado_cuerpo
