"""
Preguntas de deudas que salen al final de la respuesta del bot (7.1 T6b), nunca como mensaje
aparte y una sola por mensaje:

- "¿Lo divido con Juan y Ana...?" cuando el gasto que se acaba de anotar venía con "dividilo".
- "¿Tu banco te deja quedar en negativo?" cuando el mensaje dejó en negativo una cuenta de banco
  que no contestó (descubierto.py, T3): Sí anota el descubierto; No o No sé avisa que falta
  anotar algo. Si no contesta, no se vuelve a preguntar por esa cuenta en 30 días.
No salen si la respuesta ya trae otra pregunta u otro aviso.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select

from app.core.reglas_texto_wpp import _sin_cursiva
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.routers.whatsapp import deudas_reparto_wpp
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import (
    _buscar_propuesta_pendiente,
    _buscar_slot_filling_activo,
)
from app.routers.whatsapp.detectors import _es_confirmacion
from app.routers.whatsapp.deudas_wpp import INTENT_ACCION, TEXTO_NEGATIVO, _guardar, texto_error
from app.services import whatsapp_service
from app.services.deudas import descubierto
from app.services.deudas.errores import ErrorDeuda
from app.services.evento_service import emitir_evento_actualizacion
from app.utils.texto import normalizar_texto

logger = logging.getLogger(__name__)

ACCION_DESCUBIERTO = "descubierto"
INTENT_DESCUBIERTO = "descubierto"
INTENT_DIVIDIR = "deuda"
DIAS_SIN_REPETIR = 30

TEXTO_SI = "Listo, lo tengo en cuenta."
TEXTO_NO = "Entonces seguramente falta anotar algo en {cuenta}."
TEXTO_NO_COMO = "Podés poner cuánto tiene hoy en miargentum.com"
_RX_NO_SE = r"(?:no (?:lo )?se|nose|ni idea|no estoy segur[oa]|no tengo idea)"


def _dejar_pregunta(ctx: ContextoMensaje, texto: str, intent: str, estado: dict) -> None:
    ctx.db.add(ConversacionWpp(
        usuario_id=ctx.usuario.id,
        wamid=None,
        mensaje_usuario="",
        tipo_mensaje=TipoMensajeWpp.TEXTO,
        transcripcion=None,
        mensaje_bot=texto,
        intent_detectado=intent,
        entidades=estado,
        accion_ejecutada=None,
        confianza=Decimal("1.000"),
        slot_filling_activo=True,
        slot_filling_estado=estado,
        fecha=datetime.now(timezone.utc),
    ))
    ctx.db.commit()


def _ya_pregunto(ctx: ContextoMensaje, billetera_id: UUID) -> bool:
    desde = datetime.now(timezone.utc) - timedelta(days=DIAS_SIN_REPETIR)
    filas = ctx.db.execute(
        select(ConversacionWpp.entidades).where(
            ConversacionWpp.usuario_id == ctx.usuario.id,
            ConversacionWpp.intent_detectado == INTENT_DESCUBIERTO,
            ConversacionWpp.fecha >= desde,
        )
    ).scalars().all()
    return any((e or {}).get("billetera_id") == str(billetera_id) for e in filas)


def _pregunta_descubierto(ctx: ContextoMensaje, dicho: str) -> tuple[str | None, dict | None]:
    """La pregunta para una cuenta que este mensaje dejó en negativo."""
    marca = TEXTO_NEGATIVO.format(cuenta="")
    negativas = [ln for ln in dicho.split("\n") if ln.endswith(marca)]
    if not negativas:
        return None, None
    for est in descubierto.saldos_negativos(ctx.db, ctx.usuario.id):
        if (
            est.estado != descubierto.PREGUNTA
            or TEXTO_NEGATIVO.format(cuenta=est.nombre) not in negativas
            or _ya_pregunto(ctx, est.billetera_id)
        ):
            continue
        # Con varias cuentas en negativo, la pregunta dice de cuál habla
        texto = descubierto.TEXTO_PREGUNTA if len(negativas) == 1 else (
            f"¿{est.nombre} te deja quedar en negativo?"
        )
        return texto, {
            "intent_origen": INTENT_ACCION, "accion": ACCION_DESCUBIERTO,
            "datos_faltantes": ["respuesta_descubierto"], "billetera_id": str(est.billetera_id),
            "cuenta": est.nombre,
        }
    return None, None


def agregar_preguntas_deudas(ctx: ContextoMensaje, dt_inicio: datetime) -> bool:
    """
    Suma la pregunta de deudas que corresponda al final de la respuesta. Ante cualquier error:
    rollback y False, no propaga (la respuesta sale igual).
    """
    try:
        buzon = whatsapp_service.buzon_actual()
        if not ctx.usuario or buzon is None or not buzon.partes:
            return False
        texto, estado = deudas_reparto_wpp.preguntar_reparto(ctx, dt_inicio)
        intent = INTENT_DIVIDIR
        dicho = "\n".join(buzon.partes)
        if "?" in _sin_cursiva(dicho) or buzon.tiene_aviso():
            return False
        if _buscar_propuesta_pendiente(ctx.usuario.id, ctx.db) or _buscar_slot_filling_activo(
            ctx.usuario.id, ctx.db
        ):
            return False
        if texto is None:
            texto, estado = _pregunta_descubierto(ctx, dicho)
            intent = INTENT_DESCUBIERTO
        if texto is None or not buzon.agregar_aviso(texto, "pregunta_deudas"):
            return False
        if estado is not None:
            _dejar_pregunta(ctx, texto, intent, estado)
        return True
    except Exception as exc:
        ctx.db.rollback()
        logger.error("Error al procesar agregar_preguntas_deudas: %s", exc, exc_info=True)
        return False


def responder_descubierto(
    ctx: ContextoMensaje, conv: ConversacionWpp, estado: dict, texto: str, hoy: date
) -> bool:
    """Sí, No o No sé; otra cosa cierra la pregunta y sigue su camino."""
    norm = normalizar_texto(texto).rstrip(".!")
    if _es_confirmacion(texto):
        respuesta = descubierto.SI
    elif re.fullmatch(r"no+|no,? gracias", norm):
        respuesta = descubierto.NO
    elif re.fullmatch(_RX_NO_SE, norm):
        respuesta = descubierto.NO_SE
    else:
        conv.slot_filling_activo = False
        ctx.db.commit()
        return False
    conv_id = conv.id
    try:
        est = descubierto.responder(
            ctx.db, ctx.usuario.id, UUID(estado["billetera_id"]), respuesta, hoy=hoy
        )
        conv.slot_filling_activo = False
        emitir_evento_actualizacion(ctx.db, ctx.usuario.id, "billeteras")
        if respuesta == descubierto.SI:
            salida = f"{TEXTO_SI}\n{est.texto}"
        else:
            salida = f"{TEXTO_NO.format(cuenta=est.nombre)}\n{TEXTO_NO_COMO}"
    except ErrorDeuda as e:
        ctx.db.rollback()
        conv = ctx.db.get(ConversacionWpp, conv_id)
        if conv is not None:
            conv.slot_filling_activo = False
        salida = texto_error(e)
    _guardar(ctx, salida, None)
    return True
