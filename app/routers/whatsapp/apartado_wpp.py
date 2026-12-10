# -*- coding: utf-8 -*-
"""
Apartados nuevos por WhatsApp (fase_vc4d y fase_vb_apartado; decisiones 10A, D-AP, 6A y 20A).

"abrí una reserva para vacaciones en mercado pago con 20000" pregunta:
  ¿Creo el apartado Vacaciones en Mercado Pago con $20.000?
Sí crea el apartado con ese saldo desde hoy (como el alta de la web); No no lo crea.
No se pregunta para qué es: lo deduce la app (D-AP, apartado_proposito_service).
Solo si el mensaje dice dónde y cuánto (10A). Sin nombre, se llama "Apartado".
La tasa no se pregunta: sale sola de la entidad (6A).
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.jerga import PALABRAS_DOLARES
from app.core.reglas_texto_wpp import ejemplo_wpp
from app.models.billetera import Billetera, TipoCuenta
from app.models.contenedor import Contenedor
from app.models.conversacion_wpp import ConversacionWpp
from app.models.usuario import Moneda
from app.routers.whatsapp.alta_cuenta_wpp import (
    _RX_MONEDA_SUELTA,
    _guardar,
    _limpiar_donde,
    buscar_contenedor,
    nombre_billetera_nueva,
)
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.routers.whatsapp.db_lookups import _buscar_slot_filling_activo
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion
from app.routers.whatsapp.transferencias_texto import (
    _extraer_monto_y_moneda,
    normalizar_basico,
)
from app.services import contenedores_service
from app.services.billetera_alta_service import billetera_nueva_wpp, crear_apartado_wpp
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

INTENT_ORIGEN_APARTADO = "alta_apartado"

TEXTO_APARTADO_FALTA_DATO = (
    "Para crearlo mandame dónde y cuánto, así: "
    + ejemplo_wpp("abrí un apartado en Galicia con 50000")
    + "."
)
TEXTO_APARTADO_NO = "Listo, no lo creo."
NOMBRE_APARTADO = "Apartado"

# "abrí un apartado ...", "creá una reserva ...", "nuevo apartado ..."
_RX_APARTADO = re.compile(
    r"^(?:che\s+)?(?:"
    r"(?:me\s+)?(?:abri|abrime|cree|crea|crear|creame|agrega|agregar|agregame"
    r"|suma|sumar|sumame|arme|arma|armame|me\s+hice)\s+(?:una?\s+)?(?:nuev[oa]\s+)?"
    r"|nuev[oa]\s+"
    r")(?:apartado|reserva)\b(?P<resto>.*)$"
)
_RX_EN = re.compile(r"\ben\b")
_PALABRAS_NOMBRE = {"para", "de", "del", "llamado", "llamada", "que", "se", "llama", "el", "la"}


def _limpiar_nombre(texto: str) -> str | None:
    """Nombre del apartado sin palabras sueltas al principio ("para", "de", "llamado")."""
    palabras = texto.replace(",", " ").split()
    while palabras and palabras[0] in _PALABRAS_NOMBRE:
        palabras.pop(0)
    while palabras and palabras[-1] in _PALABRAS_NOMBRE:
        palabras.pop()
    if not palabras:
        return None
    nombre = " ".join(palabras)
    return nombre[:1].upper() + nombre[1:]


def detectar_apartado(mensaje: str) -> dict | None:
    """
    Si el mensaje pide crear un apartado, devuelve {"nombre", "donde", "monto", "moneda"}
    (nombre, donde o monto pueden faltar: None). Si no es un pedido de apartado, None.
    """
    norm = normalizar_basico(mensaje).strip(" .!¡")
    m = _RX_APARTADO.match(norm)
    if not m:
        return None
    monto, moneda, resto = _extraer_monto_y_moneda(m.group("resto"))
    m_mon = _RX_MONEDA_SUELTA.search(resto)
    if m_mon:
        if moneda is None:
            moneda = "USD" if m_mon.group(1) in PALABRAS_DOLARES else "ARS"
        resto = resto[:m_mon.start()] + " " + resto[m_mon.end():]
    partes = _RX_EN.split(resto, maxsplit=1)
    nombre = _limpiar_nombre(partes[0])
    donde = _limpiar_donde(partes[1]) if len(partes) > 1 else ""
    return {
        "nombre": nombre,
        "donde": donde or None,
        "monto": monto,
        "moneda": moneda or "ARS",
    }


def nombre_libre(db: Session, contenedor_id: Any, base: str) -> str:
    """El nombre pedido o, si la billetera ya tiene una cuenta así, el siguiente libre."""
    if contenedor_id is None:
        return base
    usados = {
        normalizar_texto(n)
        for n in db.execute(
            select(Billetera.nombre).where(Billetera.contenedor_id == contenedor_id)
        ).scalars().all()
    }
    if normalizar_texto(base) not in usados:
        return base
    n = 2
    while normalizar_texto(f"{base} {n}") in usados:
        n += 1
    return f"{base} {n}"


def manejar_alta_apartado(ctx: ContextoMensaje) -> bool:
    """Pedido de apartado nuevo: pregunta Sí/No (10A) o explica qué falta."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    pedido = detectar_apartado(ctx.mensaje_texto)
    if pedido is None:
        return False
    if not pedido["donde"] or pedido["monto"] is None:
        _guardar(ctx, TEXTO_APARTADO_FALTA_DATO, None, "alta_apartado")
        return True

    db = ctx.db
    mon_enum = Moneda.USD if pedido["moneda"] == "USD" else Moneda.ARS
    monto_fmt = formatear_monto(float(pedido["monto"]), mon_enum, con_decimales=False)
    cont = buscar_contenedor(db, ctx.usuario.id, pedido["donde"])
    if cont is not None:
        try:
            contenedores_service.validar_tipo_cuenta(
                TipoCuenta.APARTADO, bool(cont.es_efectivo)
            )
        except HTTPException as exc:
            _guardar(ctx, str(exc.detail), None, "alta_apartado")
            return True
        nombre_bill, entidad = cont.nombre, cont.entidad_id
    else:
        nombre_bill, entidad = nombre_billetera_nueva(pedido["donde"])
    estado = {
        "intent_origen": INTENT_ORIGEN_APARTADO,
        "nombre": pedido["nombre"],
        "monto": float(pedido["monto"]),
        "moneda": pedido["moneda"],
        "contenedor_id": str(cont.id) if cont is not None else None,
        "nombre_billetera": nombre_bill,
        "entidad_id": entidad,
        "datos_faltantes": ["confirmar_apartado"],
    }
    quien = f"el apartado {pedido['nombre']}" if pedido["nombre"] else "un apartado"
    texto = f"¿Creo {quien} en {nombre_bill} con {monto_fmt}?"
    _guardar(ctx, texto, estado, "alta_apartado")
    return True


def _buscar_pendiente(db: Session, usuario_id: Any) -> ConversacionWpp | None:
    """La pregunta de apartado nuevo que sigue abierta, si hay."""
    conv = _buscar_slot_filling_activo(usuario_id, db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return None
    if conv.slot_filling_estado.get("intent_origen") != INTENT_ORIGEN_APARTADO:
        return None
    return conv


def manejar_respuesta_apartado(ctx: ContextoMensaje) -> bool:
    """Sí: crea el apartado con su saldo. No: no lo crea. Otra cosa: sigue su camino."""
    if not ctx.usuario:
        return False
    db = ctx.db
    conv = _buscar_pendiente(db, ctx.usuario.id)
    if conv is None:
        return False
    estado = dict(conv.slot_filling_estado)
    conv.slot_filling_activo = False
    texto = (ctx.mensaje_texto or "").strip()
    if _es_cancelacion(texto):
        conv.accion_ejecutada = "cancelada"
        _guardar(ctx, TEXTO_APARTADO_NO, None, "alta_apartado")
        return True
    if not (_es_confirmacion(texto) or texto == "1"):
        db.commit()
        return False

    mon_enum = Moneda.USD if estado.get("moneda") == "USD" else Moneda.ARS
    cont_id = estado.get("contenedor_id")
    if cont_id:
        cont = db.get(Contenedor, UUID(str(cont_id)))
    else:
        cont = billetera_nueva_wpp(
            db, ctx.usuario.id, estado["nombre_billetera"], estado.get("entidad_id")
        )
    base = estado.get("nombre") or NOMBRE_APARTADO
    cuenta = crear_apartado_wpp(
        db,
        ctx.usuario.id,
        cont,
        nombre_libre(db, cont.id, base),
        mon_enum,
        Decimal(str(estado["monto"])),
        commit=False,
    )
    db.expire(cont, ["cuentas"])
    conv.accion_ejecutada = "apartado_creado"
    monto_fmt = formatear_monto(float(estado["monto"]), mon_enum, con_decimales=False)
    hecho = f"Listo. Creé {nombre_wpp(cuenta)} con {monto_fmt}."
    _guardar(ctx, hecho, None, "alta_apartado")
    return True
