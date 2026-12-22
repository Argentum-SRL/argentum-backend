# -*- coding: utf-8 -*-
"""
app/routers/whatsapp/aviso_personas_wpp.py — Aviso contextual de una línea para movimientos
de Pagos a personas y Cobros de personas. Decisión 12.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.subcategoria import Subcategoria
from app.models.transaccion import OrigenTransaccion, Transaccion
from app.models.usuario import Usuario
from app.services import whatsapp_service
from app.services.deudas import resumen_deudas

logger = logging.getLogger(__name__)

from decimal import Decimal
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp

TEXTO_AVISO_PAGOS = (
    "Si te acordás para qué era, decime _era el súper_ y lo cambio."
)
TEXTO_AVISO_COBROS = (
    "Si te acordás qué era, decime _era un regalo_ y lo cambio."
)
TEXTO_PREGUNTA_COBRO = (
    "¿Qué era? 1) Me pagaron 2) Me devolvieron parte de un gasto "
    "3) Solo pasó por mi cuenta"
)
# 7.1 T6b: cuando alguien le debe plata en esa moneda, suma la opción 4 (deudas_cobro_wpp)
TEXTO_PREGUNTA_COBRO_DEUDAS = (
    "¿Qué era? 1) Me pagaron 2) Parte de un gasto 3) Pasó por mi cuenta 4) Me debían"
)


def _le_deben(db: Session, usuario: Usuario, transaccion_id) -> bool:
    """Si alguien le debe plata en la moneda de ese ingreso (resumen único, P5)."""
    tx = db.get(Transaccion, transaccion_id)
    if tx is None:
        return False
    moneda = getattr(tx.moneda, "value", str(tx.moneda))
    return any(r.moneda == moneda and r.saldo > 0 for r in resumen_deudas(db, usuario.id).te_deben)


def agregar_aviso_personas(
    db: Session,
    usuario: Usuario,
    dt_inicio: datetime,
) -> bool:
    """
    Agrega el aviso de contextualización si el mensaje registró transacciones
    en 'Pagos a personas' o 'Cobros de personas'.
    
    Prioridad:
    1. Si hubo al menos un movimiento en 'Pagos a personas' -> TEXTO_AVISO_PAGOS.
    2. Si hubo 'Cobros de personas' y ninguno en 'Pagos a personas':
       - Si hay exactamente una transacción -> TEXTO_PREGUNTA_COBRO (o la de deudas, con la
         opción 4, si alguien le debe plata) y crea ConversacionWpp 'que_es_esta_plata'.
       - Si hay más de una -> TEXTO_AVISO_COBROS.
    3. Ninguno -> no se agrega aviso.
    
    El recordatorio de impago tiene prioridad: buzon.agregar_aviso descarta el aviso
    si ya hay otro aviso asignado.
    """
    buzon = whatsapp_service.buzon_actual()
    if buzon is None:
        return False

    if dt_inicio.tzinfo is None:
        dt_inicio_comp = dt_inicio.replace(tzinfo=timezone.utc)
    else:
        dt_inicio_comp = dt_inicio

    try:
        # Consultar transacciones registradas desde el inicio de este mensaje con origen WhatsApp
        stmt = (
            select(Transaccion.id, Subcategoria.nombre)
            .join(Transaccion, Transaccion.subcategoria_id == Subcategoria.id)
            .where(
                Transaccion.usuario_id == usuario.id,
                Transaccion.origen.in_([OrigenTransaccion.IA_WPP, OrigenTransaccion.IA_PDF]),
                Transaccion.fecha_creacion >= dt_inicio_comp,
            )
        )
        filas = db.execute(stmt).all()
        pagos = [f for f in filas if f[1] == "Pagos a personas"]
        cobros = [f for f in filas if f[1] == "Cobros de personas"]

        if pagos:
            return buzon.agregar_aviso(TEXTO_AVISO_PAGOS, "aviso_personas")
        elif len(cobros) == 1:
            tx_id = cobros[0][0]
            con_deudas = _le_deben(db, usuario, tx_id)
            pregunta = TEXTO_PREGUNTA_COBRO_DEUDAS if con_deudas else TEXTO_PREGUNTA_COBRO
            entidades = {"transaccion_id": str(tx_id)}
            if con_deudas:
                entidades["con_deudas"] = True
            ok = buzon.agregar_aviso(pregunta, "que_es_esta_plata")
            if ok:
                nueva_conv = ConversacionWpp(
                    usuario_id=usuario.id,
                    wamid=None,
                    mensaje_usuario="",
                    tipo_mensaje=TipoMensajeWpp.TEXTO,
                    transcripcion=None,
                    mensaje_bot=pregunta,
                    intent_detectado="que_es_esta_plata",
                    entidades=entidades,
                    accion_ejecutada=None,
                    confianza=Decimal("1.000"),
                    slot_filling_activo=False,
                    slot_filling_estado=None,
                    fecha=datetime.now(timezone.utc),
                )
                db.add(nueva_conv)
                db.commit()
            return ok
        elif len(cobros) > 1:
            return buzon.agregar_aviso(TEXTO_AVISO_COBROS, "aviso_personas")

        return False
    except Exception as exc:
        logger.error("Error al procesar agregar_aviso_personas: %s", exc, exc_info=True)
        return False
