# -*- coding: utf-8 -*-
"""
Entrada de mensajes interactivos de WhatsApp (K5 Parte E y O-2).
Convierte button_reply y list_reply de Meta en el mismo texto que habría
escrito la persona, controlando toques sobre botones de mensajes anteriores.
"""
from __future__ import annotations

from sqlalchemy import or_, select

from app.models.mensaje_saliente_wpp import MensajeSalienteWpp
from app.routers.whatsapp.ayuda_wpp import manejar_toque_ayuda
from app.routers.whatsapp.contexto import ContextoMensaje
from app.services import whatsapp_service

MSG_BOTON_ANTERIOR = (
    "Ese botón es de un mensaje anterior. Usá el del último mensaje."
)
MSG_OTRA_CUENTA = "Escribí el nombre de la cuenta."
MSG_OTRA_TARJETA = "Escribí el nombre de la tarjeta."

EQUIVALENCIAS_FIJAS: dict[str, str] = {
    "k5|si": "sí",
    "k5|no": "no",
    "k5|nose": "no sé",
    "k5|total": "el total",
    "k5|cuota": "cada cuota",
}


def extraer_id_y_titulo(msg: dict) -> tuple[str, str]:
    """Extrae (id, title) de un payload interactive (button_reply o list_reply)."""
    inter = msg.get("interactive")
    if not isinstance(inter, dict):
        return "", ""
    tipo = inter.get("type")
    if tipo == "button_reply" and isinstance(inter.get("button_reply"), dict):
        datos = inter["button_reply"]
    elif tipo == "list_reply" and isinstance(inter.get("list_reply"), dict):
        datos = inter["list_reply"]
    elif isinstance(inter.get("button_reply"), dict):
        datos = inter["button_reply"]
    elif isinstance(inter.get("list_reply"), dict):
        datos = inter["list_reply"]
    else:
        return "", ""

    item_id = str(datos.get("id") or "").strip()
    title = str(datos.get("title") or "").strip()
    return item_id, title


def traducir_id_a_texto(item_id: str, title: str) -> str:
    """Traduce un id de botón o lista al texto equivalente que escribiría la persona."""
    if item_id in EQUIVALENCIAS_FIJAS:
        return EQUIVALENCIAS_FIJAS[item_id]
    if item_id.startswith("k5|op|"):
        num = item_id[len("k5|op|") :].strip()
        if num.isdigit():
            return num
    # Id desconocido o sin prefijo k5|: usar el título como texto escrito
    return title


def _es_id_con_control_anterior(item_id: str) -> bool:
    """Indica si el id requiere verificar que pertenezca al último mensaje del bot."""
    return item_id in EQUIVALENCIAS_FIJAS or item_id.startswith(
        ("k5|op|", "k5|otra|")
    )


def _es_boton_de_mensaje_anterior(ctx: ContextoMensaje) -> bool:
    """
    Control E-2: compara msg.context.id contra el último wamid_meta de respuesta
    del usuario en mensajes_salientes_wpp (ignorando avisos de tipo 'ayuda').
    """
    if ctx.usuario is None:
        return False
    ctx_obj = ctx.msg.get("context")
    context_id = (
        str(ctx_obj.get("id") or "").strip()
        if isinstance(ctx_obj, dict)
        else ""
    )
    if not context_id:
        return False

    ultimo_wamid = ctx.db.execute(
        select(MensajeSalienteWpp.wamid_meta)
        .where(
            MensajeSalienteWpp.usuario_id == ctx.usuario.id,
            MensajeSalienteWpp.tipo == "respuesta",
            MensajeSalienteWpp.enviado.is_(True),
            MensajeSalienteWpp.wamid_meta.is_not(None),
            or_(
                MensajeSalienteWpp.aviso_tipo.is_(None),
                MensajeSalienteWpp.aviso_tipo != "ayuda",
            ),
        )
        .order_by(MensajeSalienteWpp.fecha.desc(), MensajeSalienteWpp.id.desc())
        .limit(1)
    ).scalar_one_or_none()

    if not ultimo_wamid:
        return False
    return context_id != ultimo_wamid


def procesar_entrada_interactiva(ctx: ContextoMensaje) -> None:
    """
    Procesa un mensaje entrante de tipo 'interactive'.
    Si es ayuda, botón anterior u 'Otra cuenta/tarjeta', responde directo y
    marca ctx.terminado = True sin tocar ningún estado pendiente.
    En los demás casos deja el texto equivalente en ctx.mensaje_texto y
    trata el mensaje como texto para el resto del flujo.
    """
    ctx.es_interactivo = True
    item_id, title = extraer_id_y_titulo(ctx.msg)

    if not item_id and not title:
        ctx.mensaje_texto = ""
        ctx.msg_type = "text"
        return

    # Los renglones de ayuda se aceptan siempre, aunque sean de un mensaje anterior
    if item_id.startswith("k5|ayuda|"):
        clave = item_id[len("k5|ayuda|") :].strip()
        if manejar_toque_ayuda(ctx, clave):
            ctx.terminado = True
            return

    if _es_id_con_control_anterior(item_id) and _es_boton_de_mensaje_anterior(
        ctx
    ):
        whatsapp_service.marcar_aviso_tipo("ayuda")
        whatsapp_service.enviar_whatsapp(ctx.from_number, MSG_BOTON_ANTERIOR)
        ctx.terminado = True
        return

    if item_id in ("k5|otra|cuenta", "k5|otra|tarjeta"):
        msg_otra = (
            MSG_OTRA_CUENTA if item_id == "k5|otra|cuenta" else MSG_OTRA_TARJETA
        )
        whatsapp_service.marcar_aviso_tipo("ayuda")
        whatsapp_service.enviar_whatsapp(ctx.from_number, msg_otra)
        ctx.terminado = True
        return

    ctx.mensaje_texto = traducir_id_a_texto(item_id, title).strip()
    ctx.msg_type = "text"
