"""
app/routers/whatsapp_ia.py — Webhook de WhatsApp para IA conversacional de Argentum con Meta Cloud API.
Recibe webhooks JSON de Meta, los procesa con ai_service y responde vía Graph API.
"""
import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timezone

import anyio
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.core.config import settings
from app.core.database import SessionLocal
from app.models.mensaje_whatsapp_procesado import MensajeWhatsappProcesado
from app.models.usuario import Moneda
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.etapa_entrada import (
    procesar_entrada_medios_y_texto,
    procesar_vinculacion_o_desconocido,
)
from app.routers.whatsapp.etapa_handlers import procesar_estados_y_handlers_deterministicos
from app.routers.whatsapp.etapa_ia import procesar_llamada_ia_y_normalizacion
from app.routers.whatsapp.etapa_resolucion import procesar_resolucion_billetera_y_propuestas
from app.routers.whatsapp.etapa_despacho import procesar_despacho_y_respuesta
from app.routers.whatsapp.constantes import logger
from app.routers.whatsapp.db_lookups import (
    _buscar_usuario_por_telefono,
    _obtener_billeteras_activas,
    _verificar_rate_limit_registrado,
)
from app.routers.whatsapp.recordatorio_impago_wpp import agregar_recordatorio_impago
from app.routers.whatsapp.aviso_personas_wpp import agregar_aviso_personas
from app.routers.whatsapp.cobros_avisos_wpp import agregar_mes_nuevo, agregar_ya_cobraste
from app.routers.whatsapp.deudas_preguntas_wpp import agregar_preguntas_deudas
from app.routers.whatsapp.recordatorio_pagos_wpp import agregar_recordatorio_pagos
from app.routers.whatsapp.aviso_fin_de_mes_wpp import agregar_aviso_fin_de_mes
from app.routers.whatsapp.plazo_fijo_wpp import agregar_aviso_plazo_fijo
from app.routers.whatsapp.resolvers_cascada import (
    resolver_billetera_cascada,
)
from app.services import (
    cola_wpp_service,
    rate_limit_service,
    salientes_wpp_service,
    whatsapp_service,
)
from app.services.whatsapp_service import (
    marcar_leido_y_escribiendo,
)


router = APIRouter(prefix="/whatsapp", tags=["whatsapp-ia"])

MAX_MOVIMIENTOS_POR_LOTE = 10
MSG_TOPE_MOVIMIENTOS_SUPERADO = "Mandame hasta 10 movimientos por mensaje."
MSG_NO_MEZCLAR_TRANSFERENCIAS = (
    "Mandame aparte las transferencias, retiros de cajero y compras de dólares."
)

TERMINOS_BLOQUEO_MEZCLA = (
    "transferi", "transferir", "transferencia", "pase a", "pasé a",
    "extraje", "extraccion", "extracción", "cajero",
    "compre dolares", "compré dólares", "vendi dolares", "vendí dólares",
    "comprar dolares", "comprar dólares", "vender dolares", "vender dólares",
)
PATRON_BLOQUEO_MEZCLA = re.compile(
    rf"\b(?:{'|'.join(re.escape(p) for p in TERMINOS_BLOQUEO_MEZCLA)})\b"
)

PALABRAS_FUERZAN_CREDITO = [
    "credito", "crédito", "cuota", "cuotas", "en cuotas",
    "visa", "master", "mastercard", "amex", "american express", "american",
    "naranja", "cabal", "tarje", "la tarje", "la de credito", "la de crédito",
    "la credi", "tarjeta de credito", "tarjeta de crédito"
]

PALABRAS_FUERZAN_DEBITO = [
    "debito", "débito", "tarjeta de debito", "tarjeta de débito",
    "debito automatico", "débito automático"
]


@router.get("/webhook", response_class=PlainTextResponse)
async def verify_webhook(request: Request) -> PlainTextResponse:
    """
    Handshake de verificación de webhook de Meta (WhatsApp Business Cloud API).
    Meta envía hub.mode, hub.verify_token y hub.challenge por GET.
    """
    mode = request.query_params.get("hub.mode")
    verify_token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")

    if mode and verify_token and settings.WHATSAPP_VERIFY_TOKEN:
        if mode == "subscribe" and secrets.compare_digest(verify_token, settings.WHATSAPP_VERIFY_TOKEN):
            logger.info("Webhook de WhatsApp verificado exitosamente.")
            return PlainTextResponse(content=challenge or "", status_code=status.HTTP_200_OK)
        else:
            logger.warning("Fallo en verificación de Webhook: token incorrecto.")
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Verificación fallida")

    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Parámetros inválidos")


def _preprocesar_webhook_whatsapp_sync(
    body_bytes: bytes, t_inicio: float
) -> tuple[PlainTextResponse, dict | None]:
    """
    Parte A (rápida): parsea el payload, extrae identificadores y persiste el wamid
    de forma idempotente en su propia sesión de BD. Retorna inmediatamente el 200 OK y
    los datos necesarios para que la Parte B corra en background.
    """
    try:
        payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
    except Exception:
        logger.warning("Error al decodificar JSON del webhook")
        return PlainTextResponse(content="OK", status_code=status.HTTP_200_OK), None

    # Extraer mensajes del payload de Meta
    entries = payload.get("entry", [])
    if not entries:
        return PlainTextResponse(content="OK", status_code=status.HTTP_200_OK), None

    messages = []
    for entry in entries:
        for change in entry.get("changes", []):
            val = change.get("value", {})
            msgs = val.get("messages", [])
            if msgs and isinstance(msgs, list):
                messages = msgs
                break
        if messages:
            break

    if not messages:
        # Eventos de estado (sent, delivered, read, failed, etc.)
        all_statuses = []
        for entry in entries:
            for change in entry.get("changes", []):
                val = change.get("value", {})
                st_list = val.get("statuses", [])
                if isinstance(st_list, list):
                    all_statuses.extend(st_list)

        logger.info(
            "whatsapp_webhook_status_event",
            statuses=all_statuses,
        )
        if all_statuses:
            salientes_wpp_service.registrar_estados_meta(all_statuses)
            for st in all_statuses:
                if isinstance(st, dict) and st.get("status") == "failed":
                    errors = st.get("errors", [])
                    if errors and isinstance(errors, list):
                        for err in errors:
                            if isinstance(err, dict):
                                logger.warning(
                                    "whatsapp_message_status_failed",
                                    wamid=st.get("id"),
                                    recipient_id=st.get("recipient_id"),
                                    code=err.get("code"),
                                    title=err.get("title"),
                                    error_details=err,
                                )
                            else:
                                logger.warning(
                                    "whatsapp_message_status_failed",
                                    wamid=st.get("id"),
                                    recipient_id=st.get("recipient_id"),
                                    error_details=err,
                                )
                    else:
                        logger.warning(
                            "whatsapp_message_status_failed",
                            wamid=st.get("id"),
                            recipient_id=st.get("recipient_id"),
                            status_details=st,
                        )
        return PlainTextResponse(content="OK", status_code=status.HTTP_200_OK), None

    msg = messages[0]
    wamid = msg.get("id")
    from_number = msg.get("from", "")
    msg_type = msg.get("type", "text")

    db = SessionLocal()
    try:
        # Idempotencia: Verificar y persistir wamid ANTES de ejecutar lógica de negocio
        if wamid:
            wamid_existente = db.execute(
                select(MensajeWhatsappProcesado.id).where(MensajeWhatsappProcesado.wamid == wamid)
            ).scalar_one_or_none()

            if wamid_existente:
                logger.info("whatsapp_wamid_duplicado_ignorado", wamid=wamid, from_number=from_number)
                return PlainTextResponse(content="OK", status_code=status.HTTP_200_OK), None

            try:
                registro_wamid = MensajeWhatsappProcesado(
                    wamid=wamid,
                    telefono=from_number,
                    tipo_mensaje=msg_type,
                    estado=cola_wpp_service.PENDIENTE,
                    payload=cola_wpp_service.payload_de({
                        "msg": msg,
                        "from_number": from_number,
                        "msg_type": msg_type,
                    }),
                )
                db.add(registro_wamid)
                db.commit()
            except IntegrityError:
                db.rollback()
                logger.info("whatsapp_wamid_concurrente_duplicado_ignorado", wamid=wamid)
                return PlainTextResponse(content="OK", status_code=status.HTTP_200_OK), None
            except Exception as e:
                db.rollback()
                logger.error("whatsapp_error_registro_wamid", wamid=wamid, error=str(e))
    finally:
        db.close()

    t_ack = time.perf_counter() - t_inicio
    logger.info("[LATENCIA][WEBHOOK_ACK] Ack HTTP 200 retornado en: %.2fs", t_ack)

    datos_mensaje = {
        "msg": msg,
        "wamid": wamid,
        "from_number": from_number,
        "msg_type": msg_type,
        "t_inicio": t_inicio,
    }
    return PlainTextResponse(content="OK", status_code=status.HTTP_200_OK), datos_mensaje


def _procesar_mensaje_whatsapp_background(datos_mensaje: dict) -> None:
    """
    Orquestador del procesamiento asíncrono de mensajes de WhatsApp.
    Ejecuta las etapas modularizadas en app/routers/whatsapp manteniendo
    SessionLocal(), _buscar_usuario_por_telefono() y _verificar_rate_limit_registrado()
    directamente en este módulo para compatibilidad con la suite de regresión.
    """
    msg = datos_mensaje.get("msg", {})
    wamid = datos_mensaje.get("wamid")
    from_number = datos_mensaje.get("from_number", "")
    msg_type = datos_mensaje.get("msg_type", "text")
    t_inicio = datos_mensaje.get("t_inicio") or time.perf_counter()
    dt_inicio_mensaje = datetime.now(timezone.utc)

    with whatsapp_service.buzon_de_respuesta(from_number, wamid_entrante=wamid) as buzon:
        # Feedback visual temprano: marcar como leído y mostrar escribiendo
        if wamid:
            marcar_leido_y_escribiendo(wamid)

        db = SessionLocal()
        try:
            usuario = _buscar_usuario_por_telefono(from_number, db)
            if usuario:
                buzon.usuario_id = usuario.id
            else:
                buzon.tipo = "no_registrado"

            ctx = ContextoMensaje(
                datos_mensaje=datos_mensaje,
                msg=msg,
                wamid=wamid,
                from_number=from_number,
                msg_type=msg_type,
                t_inicio=t_inicio,
                db=db,
                usuario=usuario,
            )

            # Etapa 1: Vinculación o manejo de usuario desconocido
            if not usuario:
                procesar_vinculacion_o_desconocido(ctx)
                if ctx.terminado:
                    return

            # Rate limit para usuario registrado
            tel_usuario = usuario.telefono_normalizado or usuario.telefono or from_number
            permitido, motivo_rate_limit = _verificar_rate_limit_registrado(tel_usuario, es_medio=ctx.es_medio)
            if not permitido:
                logger.warning(
                    "whatsapp_rate_limit_registrado_superado",
                    usuario_id=str(usuario.id),
                    telefono=from_number,
                    motivo=motivo_rate_limit,
                )
                if rate_limit_service.avisar_una_vez("aviso_rafaga_wpp", tel_usuario, 60):
                    whatsapp_service.enviar_whatsapp(
                        from_number,
                        motivo_rate_limit,
                    )
                return

            logger.info(
                "whatsapp_webhook_mensaje_recibido",
                from_number=from_number,
                usuario_id=str(usuario.id),
                msg_type=msg_type,
            )

            # Etapa 2: Medios y texto de entrada
            procesar_entrada_medios_y_texto(ctx)
            if ctx.terminado:
                return

            if ctx.extraccion is not None:
                from app.routers.whatsapp.extraccion_documento import a_entidades
                from app.routers.whatsapp.cuentas_wpp import cuenta_para_documento, nombre_wpp
                from app.routers.whatsapp.etapa_ia import aplicar_marcas_y_memoria
                from app.routers.whatsapp.lote_documento import (
                    separar_duplicados,
                    armar_resultado_ia_documento,
                    preparar_rendimientos,
                    asignar_billeteras,
                )

                billeteras_todas = _obtener_billeteras_activas(usuario.id, db)
                billeteras_pesos = [b for b in billeteras_todas if b.moneda == Moneda.ARS]

                b_match = None
                if ctx.extraccion.billetera_texto and ctx.extraccion.documento_tipo == "captura_actividad":
                    b_match, _ = resolver_billetera_cascada(ctx.extraccion.billetera_texto, billeteras_pesos)

                if b_match:
                    b_final = b_match
                    se_asumio_defecto = False
                else:
                    b_final = cuenta_para_documento(billeteras_pesos)
                    se_asumio_defecto = True

                billetera_nombre = nombre_wpp(b_final) if b_final else "tu cuenta"

                se_asumio_principal = asignar_billeteras(
                    resultado=ctx.extraccion,
                    billeteras_pesos=billeteras_pesos,
                    billetera_defecto_nombre=billetera_nombre,
                    se_asumio_defecto=se_asumio_defecto,
                )

                entidades_raw = a_entidades(ctx.extraccion, billetera_nombre)
                rend_a_anotar, avisos_rend = preparar_rendimientos(
                    db,
                    usuario.id,
                    entidades_raw,
                    ctx.extraccion.billetera_texto,
                    ctx.extraccion.documento_tipo,
                    camino="B",
                )

                tiene_movimientos_comunes = entidades_raw.get("monto") is not None
                tiene_rendimientos_extraidos = bool(getattr(ctx.extraccion, "rendimientos", []))
                omitidos = getattr(ctx.extraccion, "omitidos", [])

                if not tiene_movimientos_comunes and tiene_rendimientos_extraidos:
                    ctx.resultado_ia = armar_resultado_ia_documento(
                        entidades=entidades_raw,
                        duplicados=[],
                        billetera_nombre=billetera_nombre,
                        se_asumio_principal=se_asumio_principal,
                        billeteras_usuario=billeteras_todas,
                        documento_tipo=ctx.extraccion.documento_tipo,
                        total_vistos=ctx.extraccion.total_vistos,
                        rendimientos_a_anotar=rend_a_anotar,
                        avisos_rendimientos=avisos_rend,
                        camino="B",
                        solo_rendimientos=True,
                        omitidos=omitidos,
                        es_pdf=ctx.es_pdf,
                        extraccion=ctx.extraccion,
                        db=db,
                        usuario_id=usuario.id,
                    )
                elif not tiene_movimientos_comunes and not tiene_rendimientos_extraidos:
                    ctx.resultado_ia = armar_resultado_ia_documento(
                        entidades=entidades_raw,
                        duplicados=[],
                        billetera_nombre=billetera_nombre,
                        se_asumio_principal=se_asumio_principal,
                        billeteras_usuario=billeteras_todas,
                        documento_tipo=ctx.extraccion.documento_tipo,
                        total_vistos=ctx.extraccion.total_vistos,
                        rendimientos_a_anotar=rend_a_anotar,
                        avisos_rendimientos=avisos_rend,
                        camino="B",
                        solo_rendimientos=False,
                        omitidos=omitidos,
                        es_pdf=ctx.es_pdf,
                        extraccion=ctx.extraccion,
                        db=db,
                        usuario_id=usuario.id,
                    )
                else:
                    aplicar_marcas_y_memoria(db, usuario.id, entidades_raw)
                    entidades_sin_dups, dups = separar_duplicados(
                        db, usuario.id, b_final, entidades_raw, billeteras_usuario=billeteras_todas
                    )

                    ctx.resultado_ia = armar_resultado_ia_documento(
                        entidades=entidades_sin_dups,
                        duplicados=dups,
                        billetera_nombre=billetera_nombre,
                        se_asumio_principal=se_asumio_principal,
                        billeteras_usuario=billeteras_todas,
                        documento_tipo=ctx.extraccion.documento_tipo,
                        total_vistos=ctx.extraccion.total_vistos,
                        rendimientos_a_anotar=rend_a_anotar,
                        avisos_rendimientos=avisos_rend,
                        camino="B",
                        solo_rendimientos=False,
                        omitidos=omitidos,
                        es_pdf=ctx.es_pdf,
                        extraccion=ctx.extraccion,
                        db=db,
                        usuario_id=usuario.id,
                    )
            else:
                # Etapa 3: Estados pendientes y handlers determinísticos
                procesar_estados_y_handlers_deterministicos(ctx)
                if ctx.terminado:
                    agregar_mes_nuevo(ctx, dt_inicio_mensaje)
                    agregar_preguntas_deudas(ctx, dt_inicio_mensaje)
                    return

                # Etapa 4: Llamada a IA y normalización de entidades
                procesar_llamada_ia_y_normalizacion(ctx)
                if ctx.terminado:
                    agregar_mes_nuevo(ctx, dt_inicio_mensaje)
                    agregar_preguntas_deudas(ctx, dt_inicio_mensaje)
                    return

                # Etapa 5: Resolución de billeteras, cuotas, lotes y propuestas
                procesar_resolucion_billetera_y_propuestas(ctx)
                if ctx.terminado:
                    agregar_mes_nuevo(ctx, dt_inicio_mensaje)
                    agregar_preguntas_deudas(ctx, dt_inicio_mensaje)
                    return

            # Etapa 6: Despacho por intent, ejecución y registro
            procesar_despacho_y_respuesta(ctx)

            # Envío saliente vía Meta Graph API
            if ctx.resultado_ia and "respuesta_usuario" in ctx.resultado_ia:
                t_envio_start = time.perf_counter()
                whatsapp_service.enviar_whatsapp(from_number, ctx.resultado_ia["respuesta_usuario"])
                t_envio_end = time.perf_counter()
                logger.info("[LATENCIA][ENVIO_META] Envío de mensaje: %.2fs", t_envio_end - t_envio_start)
                agregar_mes_nuevo(ctx, dt_inicio_mensaje)
                agregar_preguntas_deudas(ctx, dt_inicio_mensaje)
                agregar_recordatorio_impago(db, usuario)
                agregar_aviso_personas(db, usuario, dt_inicio_mensaje)
                agregar_recordatorio_pagos(db, usuario)
                agregar_aviso_fin_de_mes(db, usuario)
                agregar_aviso_plazo_fijo(db, usuario)
                agregar_ya_cobraste(ctx)

            t_total = time.perf_counter() - t_inicio
            logger.info(
                "[LATENCIA][TOTAL][TIPO=%s] Duración total del webhook: %.2fs",
                msg_type.upper(),
                t_total,
            )
            return

        except Exception as e:
            db.rollback()
            logger.error("whatsapp_webhook_error", error=str(e), exc_info=True)
            try:
                if from_number:
                    whatsapp_service.enviar_whatsapp(
                        from_number,
                        "Hubo un problema y no anoté nada. Probá de nuevo en un rato.",
                    )
            except Exception:
                logger.exception("Error al enviar mensaje de fallback")
            return

        finally:
            db.close()


def _procesar_desde_cola(datos_mensaje: dict) -> None:
    """
    Toma el mensaje en la cola durable, ejecuta el procesamiento de fondo
    y cierra la fila dejando el payload en NULL para que nunca se repita.
    """
    wamid = datos_mensaje.get("wamid")
    if not wamid:
        _procesar_mensaje_whatsapp_background(datos_mensaje)
        return

    db = SessionLocal()
    try:
        tomado = cola_wpp_service.tomar_mensaje(db, wamid, datetime.now(timezone.utc))
        if not tomado:
            logger.info("whatsapp_mensaje_ya_tomado", wamid=wamid)
            return

        try:
            _procesar_mensaje_whatsapp_background(datos_mensaje)
            estado = cola_wpp_service.LISTO
        except Exception:
            logger.exception("Falló el procesamiento de un mensaje de WhatsApp.")
            estado = cola_wpp_service.FALLO

        cola_wpp_service.cerrar_mensaje(db, wamid, estado)
    finally:
        db.close()


def _procesar_webhook_whatsapp_sync(body_bytes: bytes, t_inicio: float) -> PlainTextResponse:
    """
    Wrapper de compatibilidad para suites de regresión que ejecutan de forma síncrona.
    """
    resp, datos_mensaje = _preprocesar_webhook_whatsapp_sync(body_bytes, t_inicio)
    if datos_mensaje:
        _procesar_desde_cola(datos_mensaje)
    return resp


@router.post("/webhook", response_class=PlainTextResponse)
async def whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
) -> PlainTextResponse:
    """
    Webhook de WhatsApp Cloud API (Meta Graph API).
    Valida firma HMAC-SHA256 en el event loop, ejecuta la deduplicación de forma síncrona
    en thread worker (Parte A) respondiendo inmediatamente HTTP 200, y delega el procesamiento
    al grupo propio de 8 hilos de WhatsApp usando la fila de mensajes_whatsapp_procesados
    como cola durable (fase_j3a_cola_sse).
    """
    t_inicio = time.perf_counter()
    body_bytes = await request.body()

    # Validación de firma Meta HMAC-SHA256 obligatoria (Fail-Closed)
    if not settings.WHATSAPP_APP_SECRET:
        logger.error("WHATSAPP_APP_SECRET no configurado en el servidor")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Firma inválida o no configurada",
        )

    signature_header = request.headers.get("X-Hub-Signature-256", "")
    if not signature_header or not signature_header.startswith("sha256="):
        logger.warning("Falta o es inválido el header X-Hub-Signature-256")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Firma inválida",
        )

    expected_sig = signature_header.split("sha256=", 1)[1]
    calculated_sig = hmac.new(
        settings.WHATSAPP_APP_SECRET.encode("utf-8"),
        body_bytes,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, calculated_sig):
        logger.warning("Firma Meta HMAC-SHA256 no coincide")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Firma inválida",
        )

    resp, datos_mensaje = await anyio.to_thread.run_sync(
        _preprocesar_webhook_whatsapp_sync, body_bytes, t_inicio
    )
    if datos_mensaje:
        background_tasks.add_task(
            cola_wpp_service.ejecutar_en_pool_wpp,
            _procesar_desde_cola,
            datos_mensaje,
        )
    return resp
