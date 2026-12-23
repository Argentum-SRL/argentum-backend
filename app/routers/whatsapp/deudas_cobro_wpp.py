"""
"¿Qué era?" cuando la plata que entró es una devolución de lo prestado (7.1 T6b).

Si alguien le debe plata a la persona en esa moneda, la pregunta suma la opción 4 (Me debían); y
siempre se puede contestar "era lo que me debía Juan", aunque no estuviera anotado (P1). Usa el
mismo servicio que la web (cobros.cobrar_con_transaccion): deja de ser ingreso y baja lo que te
debe. Las otras tres opciones siguen en que_es_plata_wpp.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import or_, select

from app.core.reglas_texto_wpp import ejemplo_wpp
from app.models.conversacion_wpp import ConversacionWpp
from app.models.deuda import TipoDeuda
from app.models.transaccion import TipoTransaccion, Transaccion
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import (
    PLAZO_EXPIRACION_ESTADO_MINUTOS,
    _buscar_ultimo_movimiento_whatsapp,
)
from app.routers.whatsapp.deudas_texto_acciones_wpp import leer_me_debia
from app.routers.whatsapp.deudas_texto_wpp import nombre_para_guardar, quien_wpp
from app.routers.whatsapp.deudas_wpp import INTENT_ACCION, _guardar, _plata, texto_error
from app.services.deudas import resumen_deudas
from app.services.deudas.cobros import cobrar_con_transaccion
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import saldo_a
from app.services.evento_service import emitir_evento_actualizacion

ACCION_COBRO = "cobro_elegir"
INTENT_QUE_ERA = "que_es_esta_plata"
CERO = Decimal("0")
OPCIONES_MAXIMAS = 9
TEXTO_QUIEN = "¿Quién te devolvió?"
TEXTO_DECIME_QUIEN = "Decime quién, así: {ejemplo}."


def _pregunta_abierta(ctx: ContextoMensaje) -> Optional[ConversacionWpp]:
    """La pregunta "¿Qué era?" si es lo último que se habló, no se contestó y no venció."""
    ultima = ctx.db.execute(
        select(ConversacionWpp)
        .where(
            ConversacionWpp.usuario_id == ctx.usuario.id,
            or_(ConversacionWpp.wamid.is_(None), ConversacionWpp.wamid != ctx.wamid)
            if ctx.wamid else True,
        )
        .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
        .limit(1)
    ).scalars().first()
    if (
        ultima is None or ultima.intent_detectado != INTENT_QUE_ERA
        or ultima.accion_ejecutada is not None
    ):
        return None
    fecha = ultima.fecha if ultima.fecha.tzinfo else ultima.fecha.replace(tzinfo=timezone.utc)
    limite = datetime.now(timezone.utc) - timedelta(minutes=PLAZO_EXPIRACION_ESTADO_MINUTOS)
    return ultima if fecha >= limite else None


def _tx_de(ctx: ContextoMensaje, conv: Optional[ConversacionWpp]) -> Optional[Transaccion]:
    dato = (conv.entidades or {}).get("transaccion_id") if conv is not None else None
    return ctx.db.get(Transaccion, UUID(str(dato))) if dato else None


def cobrar(
    ctx: ContextoMensaje, transaccion_id: UUID, hoy: date, *, conv: Optional[ConversacionWpp],
    deuda_id: Optional[UUID] = None, nombre: Optional[str] = None,
) -> bool:
    """La plata que entró pasa a ser lo que devolvió esa persona."""
    db, usuario = ctx.db, ctx.usuario
    conv_id = conv.id if conv is not None else None
    try:
        deuda = cobrar_con_transaccion(
            db, usuario, transaccion_id, deuda_id=deuda_id, nombre=nombre, hoy=hoy
        )
        saldo = saldo_a(deuda, hoy)
        quien = quien_wpp(deuda.nombre)
        texto = f"Listo, es lo que te devolvió {quien}: no cuenta como ingreso.\n"
        texto += f"Te debe {_plata(saldo, deuda.moneda)}." if saldo > CERO else "Ya no te debe nada."
        if conv is not None:
            conv.accion_ejecutada = f"deuda:{deuda.id}"
        emitir_evento_actualizacion(db, usuario.id, "transacciones")
        accion = f"deuda:{deuda.id}"
    except ErrorDeuda as e:
        db.rollback()
        conv = db.get(ConversacionWpp, conv_id) if conv_id is not None else None
        if conv is not None:
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "cancelada"
        texto, accion = texto_error(e), None
    _guardar(ctx, texto, None, accion)
    return True


def _elegir(ctx: ContextoMensaje, tx: Transaccion, conv: Optional[ConversacionWpp], hoy: date) -> bool:
    moneda = getattr(tx.moneda, "value", str(tx.moneda))
    quienes = [
        r for r in resumen_deudas(ctx.db, ctx.usuario.id, hoy=hoy).te_deben
        if r.grupo_id is None and r.tipo == TipoDeuda.PERSONA.value and r.moneda == moneda and r.saldo > CERO
    ][:OPCIONES_MAXIMAS]
    if not quienes:
        ejemplo = ejemplo_wpp("era lo que me debía Juan")
        _guardar(ctx, TEXTO_DECIME_QUIEN.format(ejemplo=ejemplo), None, "falta_dato_deuda")
        return True
    if len(quienes) == 1:
        return cobrar(ctx, tx.id, hoy, conv=conv, deuda_id=quienes[0].id)
    if conv is not None:
        conv.accion_ejecutada = "respondida"
    opciones = [
        {"deuda_id": str(r.id), "texto": f"{quien_wpp(r.nombre, al_inicio=True)} {_plata(r.saldo, moneda)}"}
        for r in quienes
    ]
    lineas = [TEXTO_QUIEN] + [f"{i}. {op['texto']}" for i, op in enumerate(opciones, 1)]
    _guardar(ctx, "\n".join(lineas), {
        "intent_origen": INTENT_ACCION, "accion": ACCION_COBRO, "datos_faltantes": ["elegir_deuda"],
        "opciones": opciones, "transaccion_id": str(tx.id),
    })
    return True


def manejar_opcion_me_debian(ctx: ContextoMensaje, hoy: date) -> bool:
    """La opción 4 de "¿Qué era?" (solo si la pregunta la ofrecía)."""
    if not ctx.usuario or not re.fullmatch(r"\s*4\s*[).]?\s*", ctx.mensaje_texto or ""):
        return False
    conv = _pregunta_abierta(ctx)
    tx = _tx_de(ctx, conv)
    if tx is None or not (conv.entidades or {}).get("con_deudas"):
        return False
    return _elegir(ctx, tx, conv, hoy)


def manejar_me_debia(ctx: ContextoMensaje, hoy: date) -> bool:
    """"era lo que me debía Juan" sobre la plata de "¿Qué era?" o el último ingreso anotado."""
    leido = leer_me_debia(ctx.mensaje_texto)
    if leido is None:
        return False
    conv = _pregunta_abierta(ctx)
    tx = _tx_de(ctx, conv)
    if tx is None:
        mov, _motivo = _buscar_ultimo_movimiento_whatsapp(ctx.usuario.id, ctx.db)
        tx = mov if isinstance(mov, Transaccion) else None
    if tx is None or tx.tipo != TipoTransaccion.INGRESO:
        return False
    if leido[0] is None:
        return _elegir(ctx, tx, conv, hoy)
    return cobrar(ctx, tx.id, hoy, conv=conv, nombre=nombre_para_guardar(leido[0]))
