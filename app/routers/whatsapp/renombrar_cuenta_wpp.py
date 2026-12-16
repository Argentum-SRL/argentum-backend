# -*- coding: utf-8 -*-
"""
Cambiar el nombre de una cuenta o de una billetera por WhatsApp (09/12/2026, paso VC
del bloque de varias cuentas; 20A: lo que se hace en la web se puede hacer por
WhatsApp).

- "renombrá gimnasio a súper en mp", "cambiale el nombre a gimnasio por súper",
  "renombrá mp a mercado pago". La billetera se puede decir al final ("en mp", "de
  galicia"), pegada a la cuenta ("gimnasio de mp") o al principio ("en mp renombrá...").
- Se cambia directo, sin preguntar: es fácil de volver atrás y no mueve plata.
- Si el nombre coincide con varias cuentas, pregunta cuál con una lista numerada.
- Los nombres de las cuentas son únicos dentro de cada billetera
  (contenedores_service.cuenta_con_nombre).
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.reglas_texto_wpp import ejemplo_wpp
from app.models.billetera import Billetera
from app.models.contenedor import Contenedor
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import (
    coincide_visible,
    cuentas_de_billetera_nombrada,
    nombre_wpp,
    separar_cuenta_y_billetera,
)
from app.routers.whatsapp.db_lookups import _buscar_slot_filling_activo
from app.routers.whatsapp.detectors import _es_cancelacion
from app.routers.whatsapp.resolvers_cascada import resolver_billetera_cascada
from app.routers.whatsapp.transferencias_cuentas import billeteras_para_transferir
from app.routers.whatsapp.transferencias_texto import normalizar_basico
from app.services import contenedores_service, whatsapp_service
from app.utils.texto import normalizar_texto

INTENT_ORIGEN_RENOMBRAR = "renombrar_cuenta"
MAX_NOMBRE = 100

TEXTO_RENOMBRAR_FALTA = (
    "Decime qué cuenta y el nombre nuevo, así: "
    + ejemplo_wpp("renombrá gimnasio a súper en mp")
    + "."
)
TEXTO_RENOMBRAR_NO_ENCONTRE = (
    "No encontré esa cuenta. Mandámelo así: "
    + ejemplo_wpp("renombrá gimnasio a súper en mp")
    + "."
)
TEXTO_RENOMBRAR_LARGO = "Ese nombre es muy largo. Usá uno de 100 letras o menos."
TEXTO_RENOMBRAR_CUAL = "¿A cuál le cambio el nombre?"

_VERBO = (
    r"(?:renombra|renombrame|renombrar|renombre|renombrala|renombralo"
    r"|cambia(?:le|r)?\s+el\s+nombre\s+(?:a|de|del)"
    r"|cambiale\s+el\s+nombre\s+(?:a|de|del)"
    r"|ponele\s+de\s+nombre)"
)
_TIPO = r"(?:(?:la|mi|el)\s+)?(?:(?:cuenta|apartado|reserva|billetera)\s+(?:(?:de|del)\s+)?)?"
_RX_RENOMBRAR = re.compile(
    r"^(?:che\s+)?(?:(?:en|de)\s+(?P<pre>.+?)\s+)?" + _VERBO
    + r"\s+" + _TIPO + r"(?P<viejo>.+?)\s+(?:a|por|como)\s+(?P<nuevo>.+)$"
)


def _plano(texto: str) -> str:
    """Minúsculas y sin tildes, letra por letra (mismas posiciones que el original)."""
    return "".join(normalizar_basico(c) if c.strip() else c for c in texto)


def detectar_renombrar(mensaje: str) -> dict | None:
    """
    Si el mensaje pide cambiar un nombre, devuelve {"viejo", "nuevo", "donde"} con el
    nombre nuevo tal como lo escribió la persona. Si no es un pedido así, None.
    """
    original = (mensaje or "").strip().rstrip(".!¡ ")
    plano = _plano(original)
    if len(plano) != len(original):
        return None
    m = _RX_RENOMBRAR.match(plano)
    if not m:
        return None
    nuevo = original[m.start("nuevo"):m.end("nuevo")].strip()
    nuevo = nuevo.strip("\"'«»“”")
    return {
        "viejo": m.group("viejo").strip(),
        "nuevo": nuevo,
        "donde": (m.group("pre") or "").strip() or None,
    }


def _separar_donde_final(
    nuevo: str, cuentas: list[Billetera]
) -> tuple[str, list[Billetera] | None]:
    """'súper en mp' -> ('súper', cuentas de mp) si el final nombra una billetera."""
    plano = _plano(nuevo)
    for con in (" en ", " de ", " del "):
        pos = plano.rfind(con)
        if pos <= 0:
            continue
        der = plano[pos + len(con):].strip()
        de_billetera = cuentas_de_billetera_nombrada(der, cuentas)
        if de_billetera:
            return nuevo[:pos].strip(), de_billetera
    return nuevo, None


def _capitalizar(nombre: str) -> str:
    limpio = " ".join(nombre.split())
    return limpio[:1].upper() + limpio[1:]


def _guardar(ctx: ContextoMensaje, texto: str, estado: dict | None) -> None:
    """Guarda el ida y vuelta (con la pregunta pendiente si hay estado) y responde."""
    ctx.db.add(
        ConversacionWpp(
            usuario_id=ctx.usuario.id,
            wamid=ctx.wamid,
            mensaje_usuario=ctx.mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=texto,
            intent_detectado=INTENT_ORIGEN_RENOMBRAR,
            entidades=estado or {},
            accion_ejecutada=None,
            confianza=Decimal("1.000"),
            slot_filling_activo=estado is not None,
            slot_filling_estado=estado,
        )
    )
    ctx.db.commit()
    whatsapp_service.enviar_whatsapp(ctx.from_number, texto)


def _candidatas(viejo: str, cuentas: list[Billetera]) -> list[Billetera]:
    """Cuentas que nombra el texto (exacto, nombre visible o contención única)."""
    b, cands = resolver_billetera_cascada(viejo, cuentas)
    if b is not None:
        return [b]
    return list(cands)


def renombrar(db: Session, usuario_id: Any, cuenta: Billetera, nuevo: str) -> str:
    """Cambia el nombre de la cuenta y devuelve el texto de respuesta."""
    nuevo = _capitalizar(nuevo)
    if len(nuevo) > MAX_NOMBRE:
        return TEXTO_RENOMBRAR_LARGO
    if normalizar_texto(nuevo) == normalizar_texto(cuenta.nombre):
        return f"Ya se llama {nombre_wpp(cuenta)}."
    cont = db.get(Contenedor, cuenta.contenedor_id) if cuenta.contenedor_id else None
    if cont is not None and contenedores_service.cuenta_con_nombre(
        db, cont.id, nuevo, excluir_id=cuenta.id
    ):
        return contenedores_service.texto_nombre_tomado(nuevo, cont.nombre)
    # Si la billetera tiene una sola cuenta, la puerta única de las cuentas
    # (eventos_cuentas) le pone el mismo nombre a la billetera.
    cuenta.nombre = nuevo
    db.flush()
    db.refresh(cuenta)
    return f"Listo. Ahora se llama {nombre_wpp(cuenta)}."


def _renombrar_billetera(db: Session, usuario_id: Any, cuentas: list[Billetera], nuevo: str) -> str:
    """Cambia el nombre de la billetera (todas sus cuentas siguen igual)."""
    nuevo = _capitalizar(nuevo)
    if len(nuevo) > MAX_NOMBRE:
        return TEXTO_RENOMBRAR_LARGO
    cont_id = cuentas[0].contenedor_id
    contenedores_service.renombrar_contenedor(db, usuario_id, cont_id, nuevo, commit=False)
    return f"Listo. Ahora se llama {nuevo}."


def manejar_renombrar(ctx: ContextoMensaje) -> bool:
    """Pedido de cambio de nombre de una cuenta o billetera."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    pedido = detectar_renombrar(ctx.mensaje_texto)
    if pedido is None:
        return False
    db = ctx.db
    todas = billeteras_para_transferir(ctx.usuario.id, db)
    nuevo, ambito = _separar_donde_final(pedido["nuevo"], todas)
    if not pedido["viejo"] or not nuevo.strip():
        _guardar(ctx, TEXTO_RENOMBRAR_FALTA, None)
        return True

    universo = todas
    if pedido["donde"]:
        de_pre = cuentas_de_billetera_nombrada(pedido["donde"], todas)
        if de_pre:
            universo = de_pre
    if ambito:
        universo = ambito
    viejo = pedido["viejo"]
    if universo is todas:
        # Una billetera nombrada sola ("renombrá mp a mercado pago") cambia la billetera,
        # salvo que una cuenta se llame exactamente así.
        v_norm = normalizar_texto(viejo)
        exacta = any(normalizar_texto(b.nombre) == v_norm for b in todas)
        billetera = cuentas_de_billetera_nombrada(viejo, todas)
        if billetera and not exacta and not coincide_visible(v_norm, todas):
            texto = _renombrar_billetera(db, ctx.usuario.id, billetera, nuevo)
            _guardar(ctx, texto, None)
            return True
        sep = separar_cuenta_y_billetera(viejo, todas)
        if sep is not None:
            viejo, universo = sep

    cands = _candidatas(viejo, universo)
    if not cands:
        _guardar(ctx, TEXTO_RENOMBRAR_NO_ENCONTRE, None)
        return True
    if len(cands) > 1:
        lista = "\n".join(f"{i}. {nombre_wpp(b)}" for i, b in enumerate(cands[:10], 1))
        estado = {
            "intent_origen": INTENT_ORIGEN_RENOMBRAR,
            "nuevo": nuevo,
            "candidatas_ids": [str(b.id) for b in cands[:10]],
            "datos_faltantes": ["elegir_cuenta_renombrar"],
        }
        _guardar(ctx, f"{TEXTO_RENOMBRAR_CUAL}\n{lista}", estado)
        return True
    texto = renombrar(db, ctx.usuario.id, cands[0], nuevo)
    _guardar(ctx, texto, None)
    return True


def manejar_respuesta_renombrar(ctx: ContextoMensaje) -> bool:
    """Respuesta a "¿A cuál le cambio el nombre?" (número o nombre de la lista)."""
    if not ctx.usuario:
        return False
    db = ctx.db
    conv = _buscar_slot_filling_activo(ctx.usuario.id, db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return False
    estado = dict(conv.slot_filling_estado)
    if estado.get("intent_origen") != INTENT_ORIGEN_RENOMBRAR:
        return False
    texto = (ctx.mensaje_texto or "").strip()
    if _es_cancelacion(texto):
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "cancelada"
        _guardar(ctx, "Listo, no le cambio el nombre.", None)
        return True
    ids = [UUID(i) for i in estado.get("candidatas_ids") or []]
    cuentas = [b for b in (db.get(Billetera, i) for i in ids) if b is not None]
    norm = normalizar_texto(texto).strip(" .!¡")
    elegida = None
    if norm.isdigit():
        n = int(norm)
        if not 1 <= n <= len(cuentas):
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                f"Ese número no está en la lista. Elegí del 1 al {len(cuentas)}.",
            )
            return True
        elegida = cuentas[n - 1]
    else:
        b, _ = resolver_billetera_cascada(texto, cuentas)
        elegida = b
    conv.slot_filling_activo = False
    if elegida is None:
        db.commit()
        return False
    conv.accion_ejecutada = "cuenta_renombrada"
    _guardar(ctx, renombrar(db, ctx.usuario.id, elegida, estado["nuevo"]), None)
    return True
