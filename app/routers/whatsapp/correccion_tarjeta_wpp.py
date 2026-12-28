"""
Cambiar con qué se pagó una compra con tarjeta que todavía no se confirmó: "no, fue con la amex"
cambia la tarjeta y "no, fue con efectivo" la pasa a esa cuenta. Sin IA.
"""
from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.models.conversacion_wpp import ConversacionWpp
from app.models.usuario import Usuario
from app.routers.whatsapp.db_lookups import _obtener_tarjetas_activas
from app.routers.whatsapp.lote_tarjeta_wpp import tarjetas_nombradas
from app.routers.whatsapp.parsers import _parsear_fecha_texto
from app.routers.whatsapp.regla_registro import montos_del_texto
from app.routers.whatsapp.resolvers_cascada import ids_opciones_menu
from app.utils.texto import normalizar_texto

_RX_CORRIGE = re.compile(r"^(?:no|fue|era|con|la|mejor|en\s+realidad|me\s+equivoque|cambi\w*|pone\w*)\b")
_RX_COMPRA_NUEVA = re.compile(r"\b(?:gaste|pague|compre|cargue|saque)\b")
_CLAVES_TARJETA = (
    "tarjeta", "tarjeta_id", "tarjeta_nombre", "tarjeta_billetera_id", "cantidad_cuotas",
    "monto_cuota", "monto_total",
)


def es_propuesta_con_tarjeta(entidades: dict | None) -> bool:
    """Una sola compra con tarjeta (las listas se corrigen mandándolas de nuevo)."""
    return bool(entidades and entidades.get("tarjeta_id") and not entidades.get("transacciones_adicionales"))


def pasar_a_cuenta(entidades: dict) -> None:
    """Le saca la tarjeta a la compra: queda un gasto común por el total."""
    if es_propuesta_con_tarjeta(entidades):
        entidades["monto"] = entidades.get("monto_total") or entidades["monto"]
        for clave in _CLAVES_TARJETA:
            entidades.pop(clave, None)


def corregir_tarjeta(
    mensaje: str, usuario: Usuario, db: Session, from_number: str,
    wamid: str | None, propuesta: ConversacionWpp,
) -> bool:
    """
    Si el mensaje dice que la compra propuesta fue con otra tarjeta, arma la propuesta de nuevo (o
    pregunta cuál, si puede ser más de una). También toma el monto y la fecha si vienen en el
    mismo mensaje ("eran 80000 con la amex"). False si no habla de una tarjeta.
    """
    from app.routers.whatsapp.handlers_menus import manejar_menu_tarjeta

    norm = normalizar_texto(mensaje)
    if not es_propuesta_con_tarjeta(propuesta.entidades):
        return False
    if not _RX_CORRIGE.search(norm) or _RX_COMPRA_NUEVA.search(norm) or "debito" in norm:
        return False
    tarjetas = _obtener_tarjetas_activas(usuario.id, db)
    opciones = tarjetas_nombradas(mensaje, tarjetas)
    if not opciones:
        return False
    entidades = dict(propuesta.entidades)
    terminaciones = "".join(t.nombre for t in tarjetas)
    montos = [m for m in montos_del_texto(mensaje) if str(m) not in terminaciones]
    if montos:  # "no eran 90000, eran 80000": vale el último
        cuotas = int(entidades.get("cantidad_cuotas") or 1)
        entidades["monto"] = entidades["monto_total"] = float(montos[-1])
        entidades["monto_cuota"] = float(round(montos[-1] / cuotas, 2))
    relativa = re.search(r"\b(?:ayer|anteayer|hoy)\b", norm)
    fecha_dicha = _parsear_fecha_texto(relativa.group(0) if relativa else mensaje)
    if fecha_dicha:
        entidades["fecha"] = fecha_dicha.isoformat()  # si no se puede usar, lo avisa la propuesta
    propuesta.slot_filling_estado = {
        **entidades, "datos_faltantes": ["tarjeta"], "opciones_menu_ids": ids_opciones_menu(opciones),
    }
    propuesta.slot_filling_activo = True
    propuesta.accion_ejecutada = "descartada_por_nueva_operacion"
    # Con una sola posible se contesta sola; si no, el menú de tarjetas pregunta
    elegida = "1" if len(opciones) == 1 else mensaje
    return manejar_menu_tarjeta(elegida, usuario, db, from_number, wamid=wamid, conv_activa=propuesta)
