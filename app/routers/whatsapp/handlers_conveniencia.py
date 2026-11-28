# -*- coding: utf-8 -*-
"""
app/routers/whatsapp/handlers_conveniencia.py

Handler determinístico para consultas de "Cuotas vs contado" por WhatsApp (T2 y V1).
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import re
import structlog

from app.core.reglas_texto_wpp import ejemplo_wpp, partir_lineas_wpp
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.conveniencia_flujo import (
    INTENT_ORIGEN,
    armar_estado_pregunta,
    buscar_pregunta_pendiente,
    leer_respuesta_pendiente,
)
from app.routers.whatsapp.montos_palabras import buscar_monto
from app.routers.whatsapp.precio_contado_lote import RX_CONTADO_PASADO
from app.services import whatsapp_service
from app.services.conveniencia_motor import resolver_conveniencia
from app.services.cotizacion_reciente import CotizacionNoDisponibleError
from app.services.uso_service import registrar_evento
from app.utils.fecha import hoy_argentina
from app.utils.texto import normalizar_texto

logger = structlog.get_logger(__name__)

TRIGGERS_CONVENIENCIA = (
    "conviene",
    "contado o",
    "o contado",
    "cuotas o",
)

_RX_USD = re.compile(r"(?:us\$|u\$s|\busd\b|\bdolar(?:es)?\b|\bverdes?\b)")
# Verbos en pasado que indican compra ya hecha (salvo que diga "conviene")
_RX_PASADO_NO_CONSULTA = re.compile(
    r"\b(?:compre|pague|gaste|cobre|deposite|transferi|devolucion|"
    r"salio|saque|sacamos|compramos|pagamos|gastamos|costo)\b"
)
_RX_MARCAS_CONTADO = re.compile(
    r"\b(?:de\s+contado|al\s+contado|contado|en\s+efectivo|"
    r"efectivo|cash|de\s+una|en\s+un\s+pago|en\s+1\s+pago)\b"
)
_RX_CONTRA_VS = re.compile(r"\b(?:contra|vs\.?)\b")

_RX_CUOTAS_CSI_DE = re.compile(
    r"\b(?:en\s+)?(\d{1,3})\s*(?:cuotas?\s+(?:sin\s+interes|s/i)|"
    r"sin\s+interes|csi)\s+de\s+((?:[^?¿!¡;]|,(?=\d))+?)"
    r"(?=\s+(?:o|contra|vs\.?|contado|de\s+contado|al\s+contado|"
    r"en\s+efectivo|efectivo|cash|de\s+una|en\s+un\s+pago|"
    r"en\s+1\s+pago)\b|\s*,\s*(?!\d)|\s*[?¿!¡;]|$)"
)
_RX_CUOTAS_DE = re.compile(
    r"\b(?:en\s+)?(\d{1,3})(?:(?:\s+(?:cuotas?|pagos?))?\s+(?:de|d)\s+|\s*x\s*)"
    r"((?:[^?¿!¡;]|,(?=\d))+?)"
    r"(?=\s+(?:o|contra|vs\.?|contado|de\s+contado|al\s+contado|"
    r"en\s+efectivo|efectivo|cash|de\s+una|en\s+un\s+pago|"
    r"en\s+1\s+pago)\b|\s*,\s*(?!\d)|\s*[?¿!¡;]|$)"
)
_RX_CUOTAS_SIN_INTERES = re.compile(
    r"\b(?:en\s+)?(\d{1,3})\s*(?:cuotas?\s+(?:sin\s+interes|s/i)|"
    r"sin\s+interes|csi)\b"
)
_RX_CUOTAS_SOLO = re.compile(r"\b(?:en\s+)?(\d{1,3})\s+(?:cuotas?|pagos?)\b")


def _limpiar_para_monto(tramo: str) -> str:
    txt = re.sub(r"[?¿!¡]+", " ", tramo)
    txt = re.sub(r"(?<!\d)[.,;]+|[.,;]+(?!\d)", " ", txt)
    txt = re.sub(r"(?:us\$|u\$s|\busd\b)", " ", txt)
    txt = re.sub(r"\b(\d+(?:[.,]\d+)?)\s+millon(?:es)?\b", r"\1 palo", txt)
    txt = re.sub(r"\b(palo|millon)\s+medio\b", r"\1 y medio", txt)
    txt = re.sub(r"\bluca\s+media\b", "luca y media", txt)
    return " ".join(txt.split())


def _extraer_monto_y_moneda(tramo: str) -> tuple[Decimal | None, str]:
    hay_usd = bool(_RX_USD.search(tramo))
    cand = _limpiar_para_monto(tramo)
    while cand:
        val, sob = buscar_monto(cand)
        if val is None or val <= 0:
            return None, "ARS"
        if val == Decimal("1") and not re.search(r"(?:^|\s|\$)1(?:\s|$)", cand):
            cand = sob
            continue
        return Decimal(str(val)), ("USD" if hay_usd else "ARS")
    return None, "ARS"


def _enmascarar(norm: str, start: int, end: int) -> str:
    return norm[:start] + (" " * (end - start)) + norm[end:]


def _buscar_bloque_cuotas(norm: str) -> tuple[re.Match[str] | None, str]:
    m = _RX_CUOTAS_CSI_DE.search(norm)
    if m:
        return m, "csi_de"
    for m in _RX_CUOTAS_DE.finditer(norm):
        tramo_val = m.group(2).strip()
        if not tramo_val or tramo_val.split()[0] in ("una", "interes", "contado"):
            continue
        val, _ = _extraer_monto_y_moneda(tramo_val)
        if val is not None:
            return m, "de"
    m = _RX_CUOTAS_SIN_INTERES.search(norm)
    if m:
        return m, "csi"
    m = _RX_CUOTAS_SOLO.search(norm)
    if m:
        return m, "solo"
    return None, ""


def analizar_consulta_conveniencia(texto: str) -> dict | None:
    """
    Detecta consultas de 'Cuotas vs contado' y extrae precio de contado, moneda de contado,
    cantidad de cuotas, valor de cuota y moneda de cuotas (o falta='cuota').
    """
    if not texto:
        return None

    norm = normalizar_texto(texto)
    if not norm:
        return None

    m_cuotas, tipo_cuotas = _buscar_bloque_cuotas(norm)
    if m_cuotas is None:
        return None

    tiene_conviene = "conviene" in norm
    if not tiene_conviene and (
        _RX_PASADO_NO_CONSULTA.search(norm) or RX_CONTADO_PASADO.search(norm)
    ):
        return None

    dispara = any(t in norm for t in TRIGGERS_CONVENIENCIA) or (
        "contado" in norm and tipo_cuotas != ""
    )
    if not dispara:
        return None

    cantidad = int(m_cuotas.group(1))
    if cantidad < 1 or cantidad > 120:
        return None

    resto = _enmascarar(norm, m_cuotas.start(), m_cuotas.end())
    hay_marca_contado = bool(_RX_MARCAS_CONTADO.search(resto))
    if not hay_marca_contado and not (tiene_conviene and _RX_CONTRA_VS.search(resto)):
        return None

    resto_limpio = _RX_MARCAS_CONTADO.sub(" ", resto)
    precio_contado, moneda_contado = _extraer_monto_y_moneda(resto_limpio)
    if precio_contado is None or precio_contado <= 0:
        return None

    valor_cuota: Decimal | None = None
    moneda_cuotas: str | None = moneda_contado
    sin_interes = False
    falta: str | None = None

    if tipo_cuotas == "csi_de":
        valor_cuota, moneda_cuotas = _extraer_monto_y_moneda(m_cuotas.group(2))
        if valor_cuota is None or valor_cuota <= 0:
            return None
        sin_interes = True
    elif tipo_cuotas == "de":
        valor_cuota, moneda_cuotas = _extraer_monto_y_moneda(m_cuotas.group(2))
        if valor_cuota is None or valor_cuota <= 0:
            return None
        sin_interes = "sin interes" in m_cuotas.group(0) or "s/i" in m_cuotas.group(0)
    elif tipo_cuotas == "csi":
        sin_interes = True
        moneda_cuotas = moneda_contado
        valor_cuota = (precio_contado / Decimal(cantidad)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        falta = "cuota"
        moneda_cuotas = None

    return {
        "precio_contado": precio_contado,
        "moneda_contado": moneda_contado,
        "cantidad_cuotas": cantidad,
        "valor_cuota": valor_cuota,
        "moneda_cuotas": moneda_cuotas,
        "sin_interes": sin_interes,
        "falta": falta,
    }


def _armar_mensaje_pregunta_cuota() -> str:
    """Arma el texto de pregunta pendiente de valor de cuota."""
    ej = ejemplo_wpp("12 cuotas de 50 mil")
    return f"Decime cuánto es cada cuota o si son sin interés. Por ejemplo: {ej}"


def _responder_conveniencia(ctx: ContextoMensaje, consulta: dict) -> bool:
    """Responde la consulta de cuotas vs contado usando el motor único conveniencia_motor."""
    db = ctx.db
    usuario = ctx.usuario
    estado_pregunta: dict | None = None
    calculado = False

    if consulta.get("falta") == "cuota":
        msg_resp = _armar_mensaje_pregunta_cuota()
        estado_pregunta = armar_estado_pregunta(consulta)
    else:
        try:
            entrada = {
                "precio_contado": consulta["precio_contado"],
                "moneda_contado": consulta.get("moneda_contado") or "ARS",
                "cantidad_cuotas": int(consulta["cantidad_cuotas"]),
                "valor_cuota": consulta["valor_cuota"],
                "moneda_cuotas": consulta.get("moneda_cuotas") or "ARS",
                "sin_interes": bool(consulta.get("sin_interes")),
            }
            res = resolver_conveniencia(db, hoy_argentina(), entrada)
            partes = [res["titulo"], res["linea_2"], res["linea_3"]]
            if res.get("linea_cotizacion"):
                partes.append(res["linea_cotizacion"])
            msg_resp = partir_lineas_wpp("\n".join(partes))
            calculado = True
        except CotizacionNoDisponibleError as exc:
            msg_resp = str(exc)
        except Exception as exc:
            logger.warning(
                "Error calculando cuotas vs contado",
                error=str(exc),
                exc_info=True,
            )
            msg_resp = (
                "No pude calcularlo ahora. Probá de nuevo en unos minutos."
            )

    nueva_conv = ConversacionWpp(
        usuario_id=usuario.id,
        wamid=ctx.wamid,
        mensaje_usuario=ctx.mensaje_texto,
        tipo_mensaje=TipoMensajeWpp.TEXTO,
        transcripcion=None,
        mensaje_bot=msg_resp,
        intent_detectado=INTENT_ORIGEN,
        entidades={
            "precio_contado": float(consulta["precio_contado"]),
            "cantidad_cuotas": int(consulta["cantidad_cuotas"]),
            "valor_cuota": (
                float(consulta["valor_cuota"])
                if consulta.get("valor_cuota") is not None
                else None
            ),
        },
        accion_ejecutada="consulta",
        confianza=Decimal("1.000"),
        slot_filling_activo=estado_pregunta is not None,
        slot_filling_estado=estado_pregunta,
    )
    db.add(nueva_conv)
    if calculado:
        registrar_evento(db, usuario.id, "cuotas_contado_wpp", commit=False)
    db.commit()
    whatsapp_service.enviar_whatsapp(ctx.from_number, msg_resp)
    return True


def manejar_consulta_conveniencia(ctx: ContextoMensaje) -> bool:
    """Handler determinístico de 'Cuotas vs contado' antes de permitirse."""
    if not ctx.usuario:
        return False
    consulta = analizar_consulta_conveniencia(ctx.mensaje_texto)
    if consulta is None:
        return False
    return _responder_conveniencia(ctx, consulta)


def manejar_respuesta_pendiente_conveniencia(ctx: ContextoMensaje) -> bool:
    """
    Si hay una pregunta pendiente de 'Cuotas vs contado' y el mensaje trae
    el valor de cuota o 'sin interés', completa y responde; si no, cierra y sigue.
    """
    if not ctx.usuario:
        return False
    pregunta = buscar_pregunta_pendiente(ctx.db, ctx.usuario.id)
    if pregunta is None:
        return False
    consulta = leer_respuesta_pendiente(
        ctx.mensaje_texto, pregunta.slot_filling_estado
    )
    pregunta.slot_filling_activo = False
    if consulta is None:
        ctx.db.commit()
        return False
    return _responder_conveniencia(ctx, consulta)
