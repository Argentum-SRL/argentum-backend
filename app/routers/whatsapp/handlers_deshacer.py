"""Handlers de deshacer y corregir para WhatsApp."""
from __future__ import annotations

from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.transferencia_interna import TransferenciaInterna
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    OrigenTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.db_lookups import (
    _buscar_propuesta_confirmable_mas_reciente,
    _buscar_slot_filling_activo,
    _buscar_suscripcion_activa_por_nombre,
    _buscar_suscripcion_cobrada_periodo_actual,
    _buscar_transaccion_duplicada_reciente,
    _buscar_ultimo_movimiento_whatsapp,
    _obtener_billeteras_activas,
    _obtener_tarjetas_activas,
    _resolver_categoria_y_subcategoria,
)
from app.routers.whatsapp.detectors import (
    _detectar_ambiguedad_suscripcion,
    _es_cambio_precio_suscripcion,
    _es_cancelacion,
    _es_confirmacion,
    _es_consulta_suscripciones,
    _es_pedido_baja_suscripcion,
    _es_pedido_deshacer,
    _es_pedido_pago_resumen,
    _es_pregunta_billetera,
    _es_saludo,
    _parece_intento_correccion,
    _es_confirmacion_gasto_aparte,
    _es_confirmacion_lote_ambos,
    _es_confirmacion_lote_uno_solo,
    _es_confirmacion_nuevo_movimiento,
    _es_descarte_duplicado,
    _es_intento_alta_suscripcion,
    _bloquear_mezcla_en_handlers,
)
from app.services import suscripcion_service, whatsapp_service
from app.services.definiciones_service import es_devolucion_parte, es_espejo


def manejar_deshacer(
    mensaje_texto: str,
    usuario: Usuario,
    db: Session,
    from_number: str,
    wamid: str | None = None,
) -> bool:
    """
    Detección determinística de deshacer.
    """
    if not _es_pedido_deshacer(mensaje_texto):
        return False

    from app.routers.whatsapp.deshacer_corregir import _construir_propuesta_deshacer

    tx_last, motivo_err = _buscar_ultimo_movimiento_whatsapp(usuario.id, db)
    if not tx_last:
        if motivo_err in ("YA_DESHECHO", "YA_BORRADO"):
            msg_undo_resp = "No hay nada para borrar."
        elif motivo_err == "PLAZO_VENCIDO":
            msg_undo_resp = "Pasaron más de 30 minutos. Borralo en miargentum.com"
        elif motivo_err == "ES_CUOTA":
            msg_undo_resp = "Las cuotas de tarjeta no se borran por acá. Borrala en miargentum.com"
        elif motivo_err == "ES_RESUMEN":
            msg_undo_resp = "Los pagos de resumen no se borran por acá. Hacelo en miargentum.com"
        elif motivo_err == "ES_META":
            msg_undo_resp = "Los aportes a metas no se borran por acá. Hacelo en miargentum.com"
        elif motivo_err == "ES_SUSCRIPCION":
            msg_undo_resp = "Los cobros de suscripciones se cambian en miargentum.com"
        else:
            msg_undo_resp = (
                "No anotaste nada por acá en los últimos 30 minutos. "
                "Borralo en miargentum.com"
            )

        nueva_conv = ConversacionWpp(
            usuario_id=usuario.id,
            wamid=wamid,
            mensaje_usuario=mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=msg_undo_resp,
            intent_detectado="deshacer",
            entidades={},
            accion_ejecutada="sin_efecto",
            confianza=Decimal("1.000"),
            slot_filling_activo=False,
            slot_filling_estado=None,
        )
        db.add(nueva_conv)
        db.commit()
        whatsapp_service.enviar_whatsapp(from_number, msg_undo_resp)
        return True

    # Hay movimiento para deshacer: armar propuesta de confirmación
    msg_propuesta_undo = _construir_propuesta_deshacer(tx_last, db)
    if isinstance(tx_last, list):
        if tx_last and isinstance(tx_last[0], TransferenciaInterna):
            entidades_undo = {"transferencia_ids": [str(t.id) for t in tx_last]}
        else:
            entidades_undo = {"lote_ids": [str(t.id) for t in tx_last]}
    elif isinstance(tx_last, TransferenciaInterna):
        entidades_undo = {"transferencia_id": str(tx_last.id)}
    elif (
        isinstance(tx_last, Transaccion)
        and es_espejo(tx_last)
        and not es_devolucion_parte(tx_last)
    ):
        compra_id = tx_last.reintegro_de_id
        conv_reint = db.execute(
            select(ConversacionWpp)
            .where(
                ConversacionWpp.usuario_id == usuario.id,
                ConversacionWpp.accion_ejecutada == f"reintegro:{compra_id}",
            )
            .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
        ).scalars().first()
        if conv_reint:
            previo = (conv_reint.entidades or {}).get("reintegro_esperado_previo")
            entidades_undo = {
                "transaccion_id": str(tx_last.id),
                "reintegro_compra_id": str(compra_id),
                "reintegro_esperado_previo": previo,
            }
        else:
            entidades_undo = {"transaccion_id": str(tx_last.id)}
    else:
        entidades_undo = {"transaccion_id": str(tx_last.id)}
    nueva_conv = ConversacionWpp(
        usuario_id=usuario.id,
        wamid=wamid,
        mensaje_usuario=mensaje_texto,
        tipo_mensaje=TipoMensajeWpp.TEXTO,
        transcripcion=None,
        mensaje_bot=msg_propuesta_undo,
        intent_detectado="deshacer",
        entidades=entidades_undo,
        accion_ejecutada=None,
        confianza=Decimal("1.000"),
        slot_filling_activo=False,
        slot_filling_estado=None,
    )
    db.add(nueva_conv)
    db.commit()
    whatsapp_service.enviar_whatsapp(from_number, msg_propuesta_undo)
    return True


def manejar_corregir(
    mensaje_texto: str,
    usuario: Usuario,
    db: Session,
    from_number: str,
    wamid: str | None = None,
) -> bool:
    """
    Detección determinística de corregir último movimiento.
    """
    from app.routers.whatsapp.deshacer_corregir import (
        _construir_propuesta_corregir,
        _detectar_correccion_ultimo_movimiento,
    )

    tx_last_corr, motivo_corr = _buscar_ultimo_movimiento_whatsapp(usuario.id, db)
    if tx_last_corr and isinstance(tx_last_corr, Transaccion):
        # Guarda espejo (Decisión 4.b, fase_f2a)
        if es_espejo(tx_last_corr):
            if _parece_intento_correccion(mensaje_texto):
                msg_esp = "Ese movimiento es un reintegro. Para cambiarlo, entrá a miargentum.com"
                nueva_conv = ConversacionWpp(
                    usuario_id=usuario.id,
                    wamid=wamid,
                    mensaje_usuario=mensaje_texto,
                    tipo_mensaje=TipoMensajeWpp.TEXTO,
                    transcripcion=None,
                    mensaje_bot=msg_esp,
                    intent_detectado="corregir",
                    entidades={},
                    accion_ejecutada="sin_efecto",
                    confianza=Decimal("1.000"),
                    slot_filling_activo=False,
                    slot_filling_estado=None,
                )
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_esp)
                return True
            return False

        es_corr, cambios, err_corr = _detectar_correccion_ultimo_movimiento(
            mensaje_texto, usuario.id, db, tx_last_corr
        )
        if es_corr:
            if err_corr:
                nueva_conv = ConversacionWpp(
                    usuario_id=usuario.id,
                    wamid=wamid,
                    mensaje_usuario=mensaje_texto,
                    tipo_mensaje=TipoMensajeWpp.TEXTO,
                    transcripcion=None,
                    mensaje_bot=err_corr,
                    intent_detectado="corregir",
                    entidades={},
                    accion_ejecutada="error_moneda",
                    confianza=Decimal("1.000"),
                    slot_filling_activo=False,
                    slot_filling_estado=None,
                )
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, err_corr)
                return True

            if cambios:
                if "billetera_id" in cambios:
                    espejos = db.query(Transaccion).filter(
                        Transaccion.reintegro_de_id == tx_last_corr.id,
                        Transaccion.es_cuota_hija == False,
                    ).all()
                    if any(
                        es_espejo(e) and not es_devolucion_parte(e) for e in espejos
                    ):
                        msg_aviso_reint = (
                            "Primero sacá el reintegro en miargentum.com "
                            "y después cambiá la cuenta."
                        )
                        nueva_conv = ConversacionWpp(
                            usuario_id=usuario.id,
                            wamid=wamid,
                            mensaje_usuario=mensaje_texto,
                            tipo_mensaje=TipoMensajeWpp.TEXTO,
                            transcripcion=None,
                            mensaje_bot=msg_aviso_reint,
                            intent_detectado="corregir",
                            entidades={},
                            accion_ejecutada="sin_efecto",
                            confianza=Decimal("1.000"),
                            slot_filling_activo=False,
                            slot_filling_estado=None,
                        )
                        db.add(nueva_conv)
                        db.commit()
                        whatsapp_service.enviar_whatsapp(from_number, msg_aviso_reint)
                        return True

                msg_propuesta_corr = _construir_propuesta_corregir(tx_last_corr, cambios, db)
                nueva_conv = ConversacionWpp(
                    usuario_id=usuario.id,
                    wamid=wamid,
                    mensaje_usuario=mensaje_texto,
                    tipo_mensaje=TipoMensajeWpp.TEXTO,
                    transcripcion=None,
                    mensaje_bot=msg_propuesta_corr,
                    intent_detectado="corregir",
                    entidades={"transaccion_id": str(tx_last_corr.id), "cambios": cambios},
                    accion_ejecutada=None,
                    confianza=Decimal("1.000"),
                    slot_filling_activo=False,
                    slot_filling_estado=None,
                )
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_propuesta_corr)
                return True
    else:
        if _parece_intento_correccion(mensaje_texto):
            if motivo_corr == "PLAZO_VENCIDO":
                msg_resp = "Pasaron más de 30 minutos. Cambialo en miargentum.com"
            elif motivo_corr == "ES_CUOTA":
                msg_resp = "Las cuotas de tarjeta no se cambian por acá. Cambiala en miargentum.com"
            else:
                msg_resp = (
                    "No anotaste nada por acá en los últimos 30 minutos. "
                    "Cambialo en miargentum.com"
                )

            nueva_conv = ConversacionWpp(
                usuario_id=usuario.id,
                wamid=wamid,
                mensaje_usuario=mensaje_texto,
                tipo_mensaje=TipoMensajeWpp.TEXTO,
                transcripcion=None,
                mensaje_bot=msg_resp,
                intent_detectado="corregir",
                entidades={},
                accion_ejecutada="sin_efecto",
                confianza=Decimal("1.000"),
                slot_filling_activo=False,
                slot_filling_estado=None,
            )
            db.add(nueva_conv)
            db.commit()
            whatsapp_service.enviar_whatsapp(from_number, msg_resp)
            return True
    return False
