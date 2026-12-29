"""
Avisos al pie sobre cobros por WhatsApp (sueldos S5):
- "Arrancó tu mes nuevo." cuando el ingreso anotado en este mensaje abrió el mes de hoy.
- "¿Ya cobraste? Si querés, contame: _cobré 850 mil ayer_." como último aviso del buzón,
  una sola vez por pregunta y nunca junto con otro aviso o pregunta.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import logging

from sqlalchemy import select

from app.core.reglas_texto_wpp import _sin_cursiva
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.inicio_mes import InicioMes
from app.models.transaccion import Transaccion
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import (
    _buscar_propuesta_pendiente,
    _buscar_slot_filling_activo,
)
from app.services import preguntas_cobro_service, whatsapp_service
from app.services.dashboard_service import get_ciclo_fechas, sigue_al_cobro
from app.utils.fecha import hoy_argentina

logger = logging.getLogger(__name__)

INTENT_COBRO = "cobro_persona"
INTENT_PREGUNTA_COBRO = "pregunta_cobro"

TEXTO_MES_NUEVO = "Arrancó tu mes nuevo."
TEXTO_YA_COBRASTE = "¿Ya cobraste? Si querés, contame: _cobré 850 mil ayer_."

_PREFIJOS_PIDE_DATOS = (
    "Decime",
    "Mandame",
    "Escribime",
    "No te entendí",
    "Para crear",
    "Pasó mucho tiempo",
)
_INTENTS_SIN_AVISO = frozenset({
    "desconocido",
    "slot_filling",
    "tope_superado",
    "sin_billetera_moneda",
})


def _a_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def agregar_mes_nuevo(ctx: ContextoMensaje, dt_inicio: datetime) -> bool:
    """Agrega 'Arrancó tu mes nuevo.' si este mensaje abrió el mes de hoy."""
    try:
        buzon = whatsapp_service.buzon_actual()
        if not ctx.usuario or buzon is None or not buzon.partes or buzon.tiene_aviso():
            return False
        if not sigue_al_cobro(ctx.usuario):
            return False

        dicho = "\n".join(buzon.partes)
        if "?" in _sin_cursiva(dicho) or not dicho.startswith("Listo, anoté"):
            return False

        ctx.db.refresh(ctx.usuario, attribute_names=["inicios_mes"])
        hoy = hoy_argentina()
        inicio_hoy, _ = get_ciclo_fechas(ctx.usuario, hoy)

        inicio_row = ctx.db.execute(
            select(InicioMes).where(
                InicioMes.usuario_id == ctx.usuario.id,
                InicioMes.origen == "cobro",
                InicioMes.fecha == inicio_hoy,
                InicioMes.transaccion_id.is_not(None),
            )
        ).scalar_one_or_none()
        if inicio_row is None or inicio_row.transaccion_id is None:
            return False

        tx = ctx.db.get(Transaccion, inicio_row.transaccion_id)
        if tx is None or tx.fecha_creacion is None:
            return False
        if _a_utc(tx.fecha_creacion) < _a_utc(dt_inicio):
            return False

        return buzon.agregar_aviso(TEXTO_MES_NUEVO, "mes_nuevo")
    except Exception as exc:
        ctx.db.rollback()
        logger.error("Error al procesar agregar_mes_nuevo: %s", exc, exc_info=True)
        return False


def _ya_salio_pregunta(ctx: ContextoMensaje, pregunta_id: str) -> bool:
    filas = ctx.db.execute(
        select(ConversacionWpp.entidades).where(
            ConversacionWpp.usuario_id == ctx.usuario.id,
            ConversacionWpp.intent_detectado == INTENT_PREGUNTA_COBRO,
        )
    ).scalars().all()
    return any((e or {}).get("pregunta_id") == pregunta_id for e in filas)


def _dejar_pregunta_cobro(ctx: ContextoMensaje, pregunta_id: str) -> None:
    estado = {
        "intent_origen": INTENT_COBRO,
        "paso": "ya_cobraste",
        "datos_faltantes": ["ya_cobraste"],
        "pregunta_id": pregunta_id,
    }
    ctx.db.add(
        ConversacionWpp(
            usuario_id=ctx.usuario.id,
            wamid=None,
            mensaje_usuario="",
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=TEXTO_YA_COBRASTE,
            intent_detectado=INTENT_PREGUNTA_COBRO,
            entidades=estado,
            accion_ejecutada=None,
            confianza=Decimal("1.000"),
            slot_filling_activo=True,
            slot_filling_estado=estado,
            fecha=datetime.now(timezone.utc),
        )
    )
    ctx.db.commit()


def agregar_ya_cobraste(ctx: ContextoMensaje) -> bool:
    """Agrega la línea '¿Ya cobraste?' al final del buzón si corresponde."""
    try:
        buzon = whatsapp_service.buzon_actual()
        if not ctx.usuario or buzon is None or not buzon.partes:
            return False
        if buzon.tiene_aviso() or buzon.lista_ayuda:
            return False

        dicho = "\n".join(buzon.partes)
        if "?" in _sin_cursiva(dicho):
            return False
        if dicho.startswith("Listo, anoté un ingreso"):
            return False
        if dicho.startswith(_PREFIJOS_PIDE_DATOS):
            return False

        res_ia = ctx.resultado_ia or {}
        if res_ia.get("slot_filling") or res_ia.get("intent") in _INTENTS_SIN_AVISO:
            return False

        if _buscar_propuesta_pendiente(ctx.usuario.id, ctx.db) or _buscar_slot_filling_activo(
            ctx.usuario.id, ctx.db
        ):
            return False

        preg = preguntas_cobro_service.obtener_pregunta(
            ctx.db, ctx.usuario, hoy=hoy_argentina(), solo_cobro=True
        )
        if preg is None:
            return False

        preg_id_str = str(preg.id)
        if _ya_salio_pregunta(ctx, preg_id_str):
            return False

        if not buzon.agregar_aviso(TEXTO_YA_COBRASTE, "pregunta_cobro"):
            return False

        _dejar_pregunta_cobro(ctx, preg_id_str)
        return True
    except Exception as exc:
        ctx.db.rollback()
        logger.error("Error al procesar agregar_ya_cobraste: %s", exc, exc_info=True)
        return False
