"""Módulo común de la suite de regresión de WhatsApp: utilidades, grabaciones IA, colector y guarda."""
from __future__ import annotations

import sys
import os
import json
import time
import uuid
import re
import copy
import argparse
import threading
from decimal import Decimal
from contextlib import ExitStack, contextmanager
from datetime import datetime, date, time as dt_time, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import structlog
import logging
structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))

from sqlalchemy import select, text, func
from sqlalchemy.orm import sessionmaker, Session
from app.core.database import SessionLocal, engine
from app.models.usuario import Usuario, Moneda
from app.models.billetera import Billetera
from app.models.tarjeta_credito import TarjetaCredito
from app.models.grupo_cuotas import GrupoCuotas
from app.models.cuota import Cuota
from app.models.categoria import Categoria
from app.models.subcategoria import Subcategoria
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.transferencia_interna import TransferenciaInterna
from app.models.transaccion import (
    Transaccion,
    TipoTransaccion,
    OrigenTransaccion,
    EstadoVerificacionTransaccion,
    MetodoPago,
)
from app.routers.whatsapp_ia import _procesar_webhook_whatsapp_sync
from app.routers.whatsapp.propuestas import _construir_propuesta_transaccion
from app.routers.whatsapp.registro import _confirmar_propuesta_transaccion
from app.routers.whatsapp.db_lookups import _resolver_categoria_y_subcategoria
from app.services import ai_service
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.suscripcion import Suscripcion, EstadoSuscripcion, FrecuenciaSuscripcion
from app.models.historial_suscripcion import HistorialSuscripcion
from app.schemas.suscripcion import SuscripcionCreate
from app.services import suscripcion_service

# Paths y configuración
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
DIR_GRABACIONES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "grabaciones_ia"))
PROMPT_FILE = os.path.abspath(os.path.join(BASE_DIR, "app", "services", "ai_service.py"))

ESCENARIOS_IA_REAL = {
    "P7.1",  # Golosinas -> Kiosco (jerga argentina + descripción)
    "P7.2",  # Verdulería -> Verdulería (jerga argentina + descripción)
    "P7.3",  # Nafta -> Combustible (jerga argentina + descripción)
    "P7.4",  # Prepaga -> Prepaga y obra social (jerga argentina + descripción)
    "P7.5",  # Bondi -> Transporte público (jerga argentina + descripción)
    "P7.6",  # Corte de pelo -> Peluquería y belleza (jerga argentina + descripción preservada)
    "P7.7",  # Concepto raro -> Otros (prohibición de categorías inventadas + descripción)
}


def _json_serializador(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


class GestorGrabacionesIA:
    """
    Gestiona el almacenamiento y reproducción de respuestas de OpenAI para la suite de regresión.
    Evita llamadas costosas a OpenAI en escenarios que prueban lógica interna de negocio del backend.
    """
    def __init__(self, dir_grabaciones: str, ia_real: bool = False, regrabar: bool = False, forzar_grabadas: bool = False):
        self.dir_grabaciones = dir_grabaciones
        os.makedirs(self.dir_grabaciones, exist_ok=True)
        self.ia_real = ia_real
        self.regrabar = regrabar
        self.forzar_grabadas = forzar_grabadas
        self._lock = threading.Lock()
        self._escenario_actual = None
        self._call_count = 0
        self._cache_grabaciones = {}
        self.llamadas_reales = 0
        self.llamadas_grabadas = 0

    def iniciar_escenario(self, escenario_id: str):
        with self._lock:
            self._escenario_actual = escenario_id
            self._call_count = 0

    def _ruta_grabacion(self, escenario_id: str) -> str:
        safe_id = re.sub(r"[^\w\-.]", "_", escenario_id)
        return os.path.join(self.dir_grabaciones, f"{safe_id}.json")

    def _cargar_grabacion(self, escenario_id: str) -> dict | None:
        if escenario_id in self._cache_grabaciones:
            return self._cache_grabaciones[escenario_id]
        ruta = self._ruta_grabacion(escenario_id)
        if os.path.exists(ruta):
            try:
                with open(ruta, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._cache_grabaciones[escenario_id] = data
                    return data
            except Exception:
                return None
        return None

    def _guardar_grabacion(self, escenario_id: str, data: dict):
        ruta = self._ruta_grabacion(escenario_id)
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=_json_serializador)
        self._cache_grabaciones[escenario_id] = data

    def procesar(self, fn_real, mensaje, usuario, db, historial=None, estado_previo=None):
        with self._lock:
            esc_id = self._escenario_actual or "GENERAL"
            idx = self._call_count
            self._call_count += 1

        debe_usar_ia_real = (
            self.ia_real or 
            self.regrabar or 
            (esc_id in ESCENARIOS_IA_REAL and not self.forzar_grabadas)
        )

        if debe_usar_ia_real:
            with self._lock:
                self.llamadas_reales += 1
            res = fn_real(mensaje, usuario, db, historial=historial, estado_previo=estado_previo)
            if self.regrabar or not os.path.exists(self._ruta_grabacion(esc_id)):
                with self._lock:
                    rec = self._cargar_grabacion(esc_id) or {
                        "escenario_id": esc_id,
                        "fecha_grabacion": datetime.now(timezone.utc).isoformat(),
                        "llamadas": []
                    }
                    if idx == 0 and self.regrabar:
                        rec["llamadas"] = []
                        rec["fecha_grabacion"] = datetime.now(timezone.utc).isoformat()
                    rec["llamadas"].append({
                        "call_idx": idx,
                        "mensaje": mensaje,
                        "respuesta": res
                    })
                    self._guardar_grabacion(esc_id, rec)
            return res

        # Modo replay
        rec = self._cargar_grabacion(esc_id)
        if rec and "llamadas" in rec and idx < len(rec["llamadas"]):
            llamada_rec = rec["llamadas"][idx]
            msg_rec = llamada_rec.get("mensaje")
            if (
                msg_rec is not None
                and str(msg_rec).strip() != str(mensaje or "").strip()
            ):
                print(f"  [DESALINEADO] Escenario {esc_id} llamada #{idx}")
            with self._lock:
                self.llamadas_grabadas += 1
            return copy.deepcopy(llamada_rec["respuesta"])

        # No existe grabación previa para esta llamada: llamar a IA real y guardarla
        print(f"  [GRABANDO IA] Escenario {esc_id} llamada #{idx} ('{mensaje[:40]}') no tiene grabación. Llamando a IA real y guardando...")
        with self._lock:
            self.llamadas_reales += 1
        res = fn_real(mensaje, usuario, db, historial=historial, estado_previo=estado_previo)
        with self._lock:
            if not rec:
                rec = {
                    "escenario_id": esc_id,
                    "fecha_grabacion": datetime.now(timezone.utc).isoformat(),
                    "llamadas": []
                }
            rec["llamadas"].append({
                "call_idx": idx,
                "mensaje": mensaje,
                "respuesta": res
            })
            self._guardar_grabacion(esc_id, rec)
        return res


def verificar_antiguedad_grabaciones(dir_grabaciones: str, prompt_file: str) -> tuple[bool, str]:
    if not os.path.exists(dir_grabaciones) or not os.path.exists(prompt_file):
        return True, "OK"
    grabaciones = [os.path.join(dir_grabaciones, f) for f in os.listdir(dir_grabaciones) if f.endswith(".json")]
    if not grabaciones:
        return True, "Sin grabaciones previas"
    mtime_prompt = os.path.getmtime(prompt_file)
    mtime_grabaciones = max(os.path.getmtime(g) for g in grabaciones)
    if mtime_prompt > mtime_grabaciones:
        diff_seg = int(mtime_prompt - mtime_grabaciones)
        return False, f"Las grabaciones son más viejas que app/services/ai_service.py por {diff_seg}s. Se recomienda regrabar con --regrabar."
    return True, "OK (grabaciones al día con el prompt)"


def verificar_grabaciones_sin_datos_personales(dir_grabaciones: str) -> tuple[bool, list[str]]:
    patrones_env = os.environ.get("WPP_PATRONES_PROHIBIDOS")
    if patrones_env:
        patrones_prohibidos = [p.strip().lower() for p in patrones_env.split(",") if p.strip()]
    else:
        patrones_prohibidos = [
            "password", "secret", "token", "tarjeta", "dni", "cuit", "cvu", "cbu"
        ]
    hallazgos = []
    if not os.path.exists(dir_grabaciones):
        return True, []
    for fname in os.listdir(dir_grabaciones):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(dir_grabaciones, fname)
        with open(fpath, "r", encoding="utf-8") as f:
            content = f.read().lower()
            for p in patrones_prohibidos:
                if p in content:
                    hallazgos.append(f"{fname}: contiene '{p}'")
    return len(hallazgos) == 0, hallazgos


_original_procesar_mensaje = ai_service.procesar_mensaje

def _hook_procesar_mensaje(mensaje, usuario, db, historial=None, estado_previo=None):
    if _gestor_actual is not None:
        return _gestor_actual.procesar(
            _original_procesar_mensaje,
            mensaje,
            usuario,
            db,
            historial=historial,
            estado_previo=estado_previo,
        )
    return _original_procesar_mensaje(
        mensaje, usuario, db, historial=historial, estado_previo=estado_previo
    )

ai_service.procesar_mensaje = _hook_procesar_mensaje

_disparos_guarda: int = 0

def _instalar_guarda_seguridad():
    global _disparos_guarda
    _disparos_guarda = 0

    try:
        import httpx
        _orig_client_send = httpx.Client.send
        def _guarda_client_send(self, request, *args, **kwargs):
            global _disparos_guarda
            url_str = str(getattr(request, "url", ""))
            if "graph.facebook.com" in url_str:
                _disparos_guarda += 1
                raise RuntimeError(f"GUARDA DE SEGURIDAD DISPARADA: Pedido HTTP a {url_str} interceptado en la suite")
            return _orig_client_send(self, request, *args, **kwargs)
        httpx.Client.send = _guarda_client_send
    except Exception:
        pass

    try:
        import requests
        _orig_session_send = requests.Session.send
        def _guarda_session_send(self, request, *args, **kwargs):
            global _disparos_guarda
            url_str = str(getattr(request, "url", ""))
            if "graph.facebook.com" in url_str:
                _disparos_guarda += 1
                raise RuntimeError(f"GUARDA DE SEGURIDAD DISPARADA: Pedido HTTP a {url_str} interceptado en la suite")
            return _orig_session_send(self, request, *args, **kwargs)
        requests.Session.send = _guarda_session_send
    except Exception:
        pass

_instalar_guarda_seguridad()


class ColectorSalidas:
    """
    Colector de fotos de salida por escenario:
    - mensajes enviados por el bot (orden y textual)
    - movimientos creados antes del rollback
    - conversaciones_wpp creadas (intent y accion_ejecutada)
    Sin IDs ni horas de creación.
    """
    def __init__(self, ruta_json: str):
        self.ruta_json = ruta_json
        self.salidas: dict[str, dict] = {}
        self.salidas_detalle: dict[str, list[tuple[str, bool]]] = {}
        self.interactivos: dict[str, list[dict]] = {}
        self.escenario_actual: str | None = None
        self._mensajes_escenario: list[str] = []
        self._lock = threading.Lock()

    def iniciar_escenario(self, escenario_id: str):
        with self._lock:
            self.escenario_actual = escenario_id
            self._mensajes_escenario = []
            self.salidas_detalle[escenario_id] = []
            self.interactivos[escenario_id] = []

    def registrar_mensaje(
        self,
        mensaje: str,
        lleva_texto_ia: bool = False,
        tipo_payload: str = "text",
        titulos: list[str] | None = None,
    ):
        with self._lock:
            if self.escenario_actual:
                self._mensajes_escenario.append(mensaje)
                lista = self.salidas_detalle.setdefault(self.escenario_actual, [])
                lista.append((mensaje, bool(lleva_texto_ia)))
                lista_int = self.interactivos.setdefault(self.escenario_actual, [])
                lista_int.append(
                    {
                        "texto": mensaje,
                        "tipo": tipo_payload,
                        "titulos": list(titulos or []),
                    }
                )

    def registrar_salida_escenario(self, escenario_id: str, movimientos: list[dict], conversaciones: list[dict]):
        with self._lock:
            mensajes = list(self._mensajes_escenario)
            if escenario_id == "P5.6":
                mensajes = sorted(mensajes)
            self.salidas[escenario_id] = {
                "mensajes": mensajes,
                "movimientos": movimientos,
                "conversaciones": conversaciones,
            }

    def guardar(self):
        if not self.ruta_json:
            return
        p = Path(self.ruta_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(self.salidas, f, ensure_ascii=False, indent=2)
        # Guardar tipo y títulos de cada mensaje aparte (K5 T-3)
        marca = p.name[len("salidas_") :] if p.name.startswith("salidas_") else p.name
        ruta_int = p.parent / f"interactivos_{marca}"
        volcado_int = {
            eid: [{"tipo": it["tipo"], "titulos": it["titulos"]} for it in items]
            for eid, items in self.interactivos.items()
        }
        with open(ruta_int, "w", encoding="utf-8") as f_int:
            json.dump(volcado_int, f_int, ensure_ascii=False, indent=2)

_colector_salidas: ColectorSalidas | None = None


def _extraer_info_payload(payload: dict) -> tuple[str, list[str]]:
    """Devuelve ('text'|'button'|'list', titulos) a partir de un payload Meta."""
    if not isinstance(payload, dict) or payload.get("type") != "interactive":
        return "text", []
    inter = payload.get("interactive")
    if not isinstance(inter, dict):
        return "text", []
    tipo_i = inter.get("type")
    accion = inter.get("action") or {}
    if tipo_i == "button":
        titulos = [
            b["reply"]["title"]
            for b in accion.get("buttons", [])
            if isinstance(b, dict) and isinstance(b.get("reply"), dict)
        ]
        return "button", titulos
    if tipo_i == "list":
        titulos = [
            r["title"]
            for sec in accion.get("sections", [])
            if isinstance(sec, dict)
            for r in sec.get("rows", [])
            if isinstance(r, dict) and "title" in r
        ]
        return "list", titulos
    return "text", []


def resumir_botones_suite(
    interactivos_por_escenario: dict[str, list[dict]],
) -> tuple[int, int, int, list[str]]:
    """Cuenta mensajes con pregunta cerrada u opciones y cuántos salieron interactivos."""
    from app.services.wpp_interactivos import armar_interactivo

    con_pregunta = 0
    con_interactivo = 0
    como_texto = 0
    escenarios_texto: list[str] = []
    for eid, items in interactivos_por_escenario.items():
        for it in items:
            txt = it.get("texto", "")
            if armar_interactivo(txt) is None:
                continue
            con_pregunta += 1
            if it.get("tipo") in ("button", "list"):
                con_interactivo += 1
            else:
                como_texto += 1
                if eid not in escenarios_texto:
                    escenarios_texto.append(eid)
    return con_pregunta, con_interactivo, como_texto, escenarios_texto


def revisar_reglas_textos_suite(
    salidas_por_escenario: dict[str, list],
) -> list[tuple[str, str, list[str]]]:
    """Aplica problemas_texto_wpp a mensajes no-IA de la suite."""
    hallazgos: list[tuple[str, str, list[str]]] = []
    for eid, items in salidas_por_escenario.items():
        for item in items:
            if isinstance(item, dict):
                texto = item.get("texto", "")
                es_ia = bool(item.get("lleva_texto_ia", False))
            elif isinstance(item, tuple):
                texto, es_ia = item[0], bool(item[1])
            else:
                texto, es_ia = str(item), False
            if es_ia:
                continue
            cods = problemas_texto_wpp(texto)
            if cods:
                hallazgos.append((eid, texto, cods))
    return hallazgos


def _normalizar_accion_ejecutada(accion: str | None) -> str | None:
    if accion is None:
        return None
    return re.sub(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', '<ID>', str(accion))

USUARIO_PRUEBAS_EMAIL = "testingadmin@argentum.com"
TELEFONO_TEST = "5491100000000"

def make_payload(from_number: str, message: str, wamid: str | None = None) -> bytes:
    if not wamid:
        wamid = f"wamid_reg_{uuid.uuid4().hex[:12]}"
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": from_number or TELEFONO_TEST,
                                    "type": "text",
                                    "text": {"body": message},
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    return json.dumps(payload).encode("utf-8")


def make_payload_interactive(
    from_number: str,
    *,
    tipo: str,
    item_id: str,
    title: str,
    wamid: str | None = None,
) -> bytes:
    """Arma un webhook Meta de tipo interactive (sin context, para la suite)."""
    if not wamid:
        wamid = f"wamid_int_{uuid.uuid4().hex[:12]}"
    clave = "button_reply" if tipo == "button_reply" else "list_reply"
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": from_number or TELEFONO_TEST,
                                    "type": "interactive",
                                    "interactive": {
                                        "type": clave,
                                        clave: {"id": item_id, "title": title},
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    return json.dumps(payload).encode("utf-8")


def make_payload_image(
    from_number: str = TELEFONO_TEST,
    media_id: str = "media_img_test",
    caption: str = "",
    mime_type: str = "image/jpeg",
    wamid: str | None = None,
) -> bytes:
    if not wamid:
        wamid = f"wamid_img_{uuid.uuid4().hex[:12]}"
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": from_number or TELEFONO_TEST,
                                    "type": "image",
                                    "image": {
                                        "id": media_id,
                                        "mime_type": mime_type,
                                        "caption": caption,
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    return json.dumps(payload).encode("utf-8")

_testingadmin_id = None

def _mock_buscar_usuario_testingadmin(from_number, db_session):
    global _testingadmin_id
    if _testingadmin_id is None:
        _testingadmin_id = db_session.execute(
            select(Usuario.id).where(Usuario.email == USUARIO_PRUEBAS_EMAIL)
        ).scalar_one_or_none()
    u = db_session.get(Usuario, _testingadmin_id)
    if not u or u.email != USUARIO_PRUEBAS_EMAIL:
        raise RuntimeError(f"ABORT CRITICO: Intento de resolución a usuario no-testingadmin: {getattr(u, 'email', None)}")
    return u


_lock_metricas_envio = threading.Lock()
_conteo_envios_por_entrante: dict[str, int] = {}
_conteo_sin_entrante: int = 0
_escenarios_con_partes_multiples: list[str] = []


reiniciar_metricas_envio = lambda: (
    _lock_metricas_envio.acquire(),
    _conteo_envios_por_entrante.clear(),
    globals().__setitem__("_conteo_sin_entrante", 0),
    _escenarios_con_partes_multiples.clear(),
    _lock_metricas_envio.release(),
    None
)[-1]


obtener_metricas_envio = lambda: (
    _lock_metricas_envio.acquire(),
    (
        max(_conteo_envios_por_entrante.values()) if _conteo_envios_por_entrante else 0,
        len(_conteo_envios_por_entrante),
        _conteo_sin_entrante,
        list(_escenarios_con_partes_multiples),
    ),
    _lock_metricas_envio.release(),
)[1]


@contextmanager
def hoy_fijo(fecha: date, hora: dt_time = dt_time(12, 0)):
    """Parchea hoy_argentina y ahora_argentina en app.* y revierte al salir."""
    from app.utils.fecha import TZ_ARGENTINA

    dt_fijo = datetime.combine(fecha, hora, tzinfo=TZ_ARGENTINA)
    fn_hoy = lambda: fecha
    fn_ahora = lambda: dt_fijo
    with ExitStack() as stack:
        stack.enter_context(patch("app.utils.fecha.hoy_argentina", fn_hoy))
        stack.enter_context(patch("app.utils.fecha.ahora_argentina", fn_ahora))
        for nombre, mod in list(sys.modules.items()):
            if not nombre.startswith("app.") or mod is None:
                continue
            if hasattr(mod, "hoy_argentina"):
                stack.enter_context(patch.object(mod, "hoy_argentina", fn_hoy))
            if hasattr(mod, "ahora_argentina"):
                stack.enter_context(patch.object(mod, "ahora_argentina", fn_ahora))
        mod_tx = sys.modules.get("app.services.transaccion_service")
        if mod_tx is not None and hasattr(mod_tx, "_hoy_argentina"):
            stack.enter_context(patch.object(mod_tx, "_hoy_argentina", fn_hoy))
        yield


def run_isolated(fn):
    """Ejecuta una función en una transacción aislada que siempre termina en rollback."""
    conn = engine.connect()
    trans = conn.begin()
    respuestas = []
    BoundSession = sessionmaker(bind=conn, join_transaction_mode="create_savepoint")

    tx_ids_antes = set(conn.execute(select(Transaccion.id)).scalars().all())
    conv_ids_antes = set(conn.execute(select(ConversacionWpp.id)).scalars().all())

    def _mock_envio(numero, payload, **kwargs):
        texto = kwargs.get("texto", "")
        lleva_ia = bool(kwargs.get("lleva_texto_ia", False))
        tipo_p, titulos_p = _extraer_info_payload(payload)
        respuestas.append((numero, texto))
        if _colector_salidas is not None:
            _colector_salidas.registrar_mensaje(
                texto,
                lleva_texto_ia=lleva_ia,
                tipo_payload=tipo_p,
                titulos=titulos_p,
            )

        wamid_ent = kwargs.get("wamid_entrante")
        partes = kwargs.get("partes", 1)

        with _lock_metricas_envio:
            if wamid_ent is not None:
                _conteo_envios_por_entrante[wamid_ent] = _conteo_envios_por_entrante.get(wamid_ent, 0) + 1
            else:
                global _conteo_sin_entrante
                _conteo_sin_entrante += 1

            if partes > 1:
                esc_id = None
                if _colector_salidas and _colector_salidas.escenario_actual:
                    esc_id = _colector_salidas.escenario_actual
                elif _gestor_actual and _gestor_actual._escenario_actual:
                    esc_id = _gestor_actual._escenario_actual
                if esc_id and esc_id not in _escenarios_con_partes_multiples:
                    _escenarios_con_partes_multiples.append(esc_id)

        return True

    try:
        # Modularización WhatsApp: Un solo camino de envío vía whatsapp_service._enviar_registrado.
        with patch("app.routers.whatsapp_ia.SessionLocal", BoundSession), \
             patch("app.routers.whatsapp_ia._buscar_usuario_por_telefono", side_effect=_mock_buscar_usuario_testingadmin), \
             patch("app.services.whatsapp_service._enviar_registrado", side_effect=_mock_envio), \
             patch("app.routers.whatsapp_ia._verificar_rate_limit_registrado", return_value=(True, None)), \
             patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
             patch("app.routers.whatsapp_ia.agregar_ya_cobraste", return_value=False), \
             patch("app.routers.whatsapp_ia.agregar_recordatorio_impago", return_value=False):
            res = fn(conn, BoundSession, respuestas)

            if _colector_salidas is not None and _colector_salidas.escenario_actual:
                sess_col = BoundSession()
                try:
                    if tx_ids_antes:
                        tx_nuevas = sess_col.execute(
                            select(Transaccion).where(Transaccion.id.not_in(tx_ids_antes))
                        ).scalars().all()
                    else:
                        tx_nuevas = sess_col.execute(select(Transaccion)).scalars().all()

                    cat_map = dict(sess_col.execute(select(Categoria.id, Categoria.nombre)).all())
                    subcat_map = dict(sess_col.execute(select(Subcategoria.id, Subcategoria.nombre)).all())
                    bill_map = dict(sess_col.execute(select(Billetera.id, Billetera.nombre)).all())

                    movs = []
                    for tx in tx_nuevas:
                        movs.append({
                            "tipo": tx.tipo.value if hasattr(tx.tipo, "value") else str(tx.tipo),
                            "monto": float(tx.monto),
                            "moneda": tx.moneda.value if hasattr(tx.moneda, "value") else str(tx.moneda),
                            "fecha": tx.fecha.isoformat() if hasattr(tx.fecha, "isoformat") else str(tx.fecha),
                            "categoria": cat_map.get(tx.categoria_id),
                            "subcategoria": subcat_map.get(tx.subcategoria_id),
                            "billetera": bill_map.get(tx.billetera_id),
                            "descripcion": tx.descripcion,
                        })
                    movs.sort(key=lambda m: (m["fecha"], m["tipo"], m["monto"], m["descripcion"], m["billetera"] or "", m["categoria"] or "", m["subcategoria"] or ""))

                    if conv_ids_antes:
                        conv_nuevas = sess_col.execute(
                            select(ConversacionWpp).where(ConversacionWpp.id.not_in(conv_ids_antes))
                        ).scalars().all()
                    else:
                        conv_nuevas = sess_col.execute(select(ConversacionWpp)).scalars().all()

                    convs = []
                    for c in conv_nuevas:
                        convs.append({
                            "intent": c.intent_detectado,
                            "accion_ejecutada": _normalizar_accion_ejecutada(c.accion_ejecutada),
                        })
                    convs.sort(key=lambda c: (c["intent"] or "", c["accion_ejecutada"] or ""))

                    _colector_salidas.registrar_salida_escenario(_colector_salidas.escenario_actual, movs, convs)
                finally:
                    sess_col.close()

            return res
    finally:
        trans.rollback()
        conn.close()


def resolver_datos_base(db: Session):
    u = db.execute(select(Usuario).where(Usuario.email == USUARIO_PRUEBAS_EMAIL)).scalars().first()
    if not u:
        raise RuntimeError(f"ABORT CRITICO: Usuario de pruebas no encontrado en base de datos: {USUARIO_PRUEBAS_EMAIL}")
    if u.email != USUARIO_PRUEBAS_EMAIL:
        raise RuntimeError(f"ABORT CRITICO: Usuario resuelto no es testingadmin: {u.email}")
    
    bills = db.execute(select(Billetera).where(Billetera.usuario_id == u.id)).scalars().all()
    return {
        USUARIO_PRUEBAS_EMAIL: {
            "usuario": u,
            "billeteras": {b.nombre: b for b in bills},
        }
    }

_gestor_actual: GestorGrabacionesIA | None = None
