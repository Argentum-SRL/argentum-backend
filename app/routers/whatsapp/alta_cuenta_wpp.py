# -*- coding: utf-8 -*-
"""
Cuentas nuevas por WhatsApp (fase_vc4c, decisiones 10A, 5A y 20A del bloque de varias
cuentas).

10A: "abrí una cuenta en Brubank con 50000" crea la cuenta con ese saldo después de un
Sí. Solo si el mensaje dice dónde y cuánto; en pesos salvo que diga dólares. Si la
billetera ya existe y no tiene cuenta en esa moneda, la cuenta nueva va adentro de esa
billetera ("Galicia · Dólares"). Si ya tiene una cuenta de día a día en esa moneda, no
crea nada. Siempre crea una cuenta de día a día (apartados y plazo fijo van aparte).
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.entidades import ENTIDADES, entidad_de_texto
from app.core.jerga import PALABRAS_DOLARES, monedas_dolares_rx, monedas_pesos_rx
from app.core.reglas_texto_wpp import ejemplo_wpp
from app.models.contenedor import Contenedor
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.usuario import Moneda
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.routers.whatsapp.db_lookups import _buscar_slot_filling_activo
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion
from app.routers.whatsapp.resolvers_cascada import ALIAS_BILLETERAS
from app.routers.whatsapp.transferencias_texto import (
    _extraer_monto_y_moneda,
    normalizar_basico,
)
from app.services import cuentas_service, whatsapp_service
from app.services.billetera_alta_service import crear_cuenta_wpp
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

INTENT_ORIGEN_ALTA = "alta_cuenta"

TEXTO_ALTA_FALTA_DATO = (
    "Para crearla mandame dónde y cuánto, así: "
    + ejemplo_wpp("abrí una cuenta en Brubank con 50000")
    + "."
)
TEXTO_ALTA_NO = "Listo, no la creo."

# "abrí una cuenta en ...", "creá una billetera nueva ...", "nueva cuenta en ..."
_RX_ALTA = re.compile(
    r"^(?:che\s+)?(?:"
    r"(?:me\s+)?(?:abri|abrime|cree|crea|crear|creame|agrega|agregar|agregame"
    r"|suma|sumar|sumame|me\s+hice)\s+(?:una?\s+)?(?:nueva\s+)?"
    r"|nueva\s+|tengo\s+una?\s+(?=(?:cuenta|billetera)\s+nueva\b)"
    r")(?:cuenta|billetera)\b(?:\s+nueva\b)?(?P<resto>.*)$"
)
_RX_MONEDA_SUELTA = re.compile(
    rf"\b(?:en|de)\s+({monedas_dolares_rx()}|{monedas_pesos_rx()})\b"
)
_PALABRAS_SOBRAN = {
    "con", "de", "del", "en", "a", "al", "la", "el", "mi", "por", "y",
    "saldo", "plata", "tengo", "hay", "que", "tiene",
}


def _limpiar_donde(texto: str) -> str:
    """Saca palabras sueltas de los bordes ("en", "con", "de"...) del nombre."""
    palabras = texto.replace(",", " ").split()
    while palabras and palabras[0] in _PALABRAS_SOBRAN:
        palabras.pop(0)
    while palabras and palabras[-1] in _PALABRAS_SOBRAN:
        palabras.pop()
    return " ".join(palabras)


def detectar_alta(mensaje: str) -> dict | None:
    """
    Si el mensaje pide crear una cuenta, devuelve {"donde", "monto", "moneda"}
    (donde o monto pueden faltar: None). Si no es un pedido de alta, None.
    """
    norm = normalizar_basico(mensaje).strip(" .!¡")
    m = _RX_ALTA.match(norm)
    if not m:
        return None
    resto = m.group("resto")
    monto, moneda, resto = _extraer_monto_y_moneda(resto)
    m_mon = _RX_MONEDA_SUELTA.search(resto)
    if m_mon:
        if moneda is None:
            moneda = "USD" if m_mon.group(1) in PALABRAS_DOLARES else "ARS"
        resto = resto[:m_mon.start()] + " " + resto[m_mon.end():]
    donde = _limpiar_donde(resto)
    return {
        "donde": donde or None,
        "monto": monto,
        "moneda": moneda or "ARS",
    }


def contenedores_activos(db: Session, usuario_id: Any) -> list[Contenedor]:
    """Billeteras de la persona con al menos una cuenta activa."""
    conts = db.execute(
        select(Contenedor).where(Contenedor.usuario_id == usuario_id)
    ).scalars().all()
    return [c for c in conts if c.estado == "activa"]


def buscar_contenedor(
    db: Session, usuario_id: Any, texto: str | None
) -> Contenedor | None:
    """
    Billetera nombrada por el texto: nombre exacto, alias ("mp") o entidad ("banco
    galicia"). Si hay ninguna o varias, None.
    """
    t = normalizar_texto(texto or "")
    if not t:
        return None
    alias = ALIAS_BILLETERAS.get(t)
    alias_norm = normalizar_texto(alias) if alias else None
    ent = entidad_de_texto(t)
    conts = contenedores_activos(db, usuario_id)
    for pred in (
        lambda c: normalizar_texto(c.nombre) == t,
        lambda c: bool(alias_norm) and normalizar_texto(c.nombre) == alias_norm,
        lambda c: bool(ent) and c.entidad_id == ent,
    ):
        elegidos = [c for c in conts if pred(c)]
        if len(elegidos) == 1:
            return elegidos[0]
        if len(elegidos) > 1:
            return None
    return None


def nombre_billetera_nueva(texto: str) -> tuple[str, str | None]:
    """Nombre y entidad de una billetera que no existe: el de la entidad o el texto."""
    ent = entidad_de_texto(texto)
    if ent and ent in ENTIDADES:
        return ENTIDADES[ent]["nombre"], ent
    limpio = texto.strip()
    return (limpio[:1].upper() + limpio[1:]), None


def nombre_cuenta_moneda(moneda: str) -> str:
    """Nombre de la cuenta nueva dentro de una billetera que ya existe."""
    return "Dólares" if moneda == "USD" else "Pesos"


def _guardar(
    ctx: ContextoMensaje, texto: str, estado: dict | None, intent: str
) -> None:
    """Guarda el ida y vuelta (con la pregunta pendiente si hay estado) y responde."""
    db = ctx.db
    db.add(
        ConversacionWpp(
            usuario_id=ctx.usuario.id,
            wamid=ctx.wamid,
            mensaje_usuario=ctx.mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=texto,
            intent_detectado=intent,
            entidades=estado or {},
            accion_ejecutada=None,
            confianza=Decimal("1.000"),
            slot_filling_activo=estado is not None,
            slot_filling_estado=estado,
        )
    )
    db.commit()
    whatsapp_service.enviar_whatsapp(ctx.from_number, texto)


def manejar_alta_cuenta(ctx: ContextoMensaje) -> bool:
    """Pedido de alta de cuenta con saldo (10A): pregunta Sí/No o explica qué falta."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    pedido = detectar_alta(ctx.mensaje_texto)
    if pedido is None:
        return False
    if not pedido["donde"] or pedido["monto"] is None:
        _guardar(ctx, TEXTO_ALTA_FALTA_DATO, None, "alta_cuenta")
        return True

    db = ctx.db
    moneda = pedido["moneda"]
    mon_enum = Moneda.USD if moneda == "USD" else Moneda.ARS
    monto_fmt = formatear_monto(float(pedido["monto"]), mon_enum, con_decimales=False)
    cont = buscar_contenedor(db, ctx.usuario.id, pedido["donde"])
    estado = {
        "intent_origen": INTENT_ORIGEN_ALTA,
        "monto": float(pedido["monto"]),
        "moneda": moneda,
        "datos_faltantes": ["confirmar_alta_cuenta"],
    }
    if cont is not None:
        ya = cuentas_service.cuenta_para_movimiento(db, ctx.usuario.id, cont.id, mon_enum)
        if ya is not None:
            _guardar(ctx, f"Ya tenés {nombre_wpp(ya)}.", None, "alta_cuenta")
            return True
        visible = f"{cont.nombre} · {nombre_cuenta_moneda(moneda)}"
        estado.update(
            {
                "contenedor_id": str(cont.id),
                "nombre": nombre_cuenta_moneda(moneda),
                "entidad_id": cont.entidad_id,
                "es_efectivo": bool(cont.es_efectivo),
                "visible": visible,
            }
        )
    else:
        nombre, ent = nombre_billetera_nueva(pedido["donde"])
        visible = nombre
        estado.update(
            {
                "contenedor_id": None,
                "nombre": nombre,
                "entidad_id": ent,
                "es_efectivo": normalizar_texto(nombre) == "efectivo",
                "visible": visible,
            }
        )
    _guardar(ctx, f"¿Creo la cuenta {visible} con {monto_fmt}?", estado, "alta_cuenta")
    return True


def buscar_alta_pendiente(db: Session, usuario_id: Any) -> ConversacionWpp | None:
    """La pregunta de alta de cuenta que sigue abierta, si hay."""
    conv = _buscar_slot_filling_activo(usuario_id, db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return None
    if conv.slot_filling_estado.get("intent_origen") != INTENT_ORIGEN_ALTA:
        return None
    return conv


def manejar_respuesta_alta_cuenta(ctx: ContextoMensaje) -> bool:
    """Sí: crea la cuenta con su saldo. No: no la crea. Otra cosa: sigue su camino."""
    if not ctx.usuario:
        return False
    conv = buscar_alta_pendiente(ctx.db, ctx.usuario.id)
    if conv is None:
        return False
    estado = dict(conv.slot_filling_estado)
    conv.slot_filling_activo = False
    texto = (ctx.mensaje_texto or "").strip()
    if _es_cancelacion(texto):
        conv.accion_ejecutada = "cancelada"
        _guardar(ctx, TEXTO_ALTA_NO, None, "alta_cuenta")
        return True
    if not (_es_confirmacion(texto) or texto == "1"):
        ctx.db.commit()
        return False

    moneda = estado.get("moneda") or "ARS"
    mon_enum = Moneda.USD if moneda == "USD" else Moneda.ARS
    cont_id = estado.get("contenedor_id")
    cuenta = crear_cuenta_wpp(
        ctx.db,
        ctx.usuario.id,
        estado["nombre"],
        mon_enum,
        estado.get("entidad_id"),
        saldo=Decimal(str(estado["monto"])),
        contenedor_id=_uuid(cont_id),
        es_efectivo=bool(estado.get("es_efectivo")),
        commit=False,
    )
    conv.accion_ejecutada = "cuenta_creada"
    monto_fmt = formatear_monto(float(estado["monto"]), mon_enum, con_decimales=False)
    visible = estado.get("visible") or cuenta.nombre
    _guardar(ctx, f"Listo. Creé {visible} con {monto_fmt}.", None, "alta_cuenta")
    return True


def _uuid(valor: Any) -> UUID | None:
    """Convierte el id guardado como texto en UUID (o None)."""
    return UUID(str(valor)) if valor else None
