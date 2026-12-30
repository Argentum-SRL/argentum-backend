"""
Etapa de entrada para WhatsApp:
1. Manejo de vinculación de cuentas y usuarios no registrados.
2. Procesamiento de medios (audio Whisper, imagen GPT-4o Vision) y validación de texto de entrada.
"""
from __future__ import annotations

from decimal import Decimal
from datetime import datetime, timedelta
import time
from uuid import UUID
from sqlalchemy import select
import structlog

from app.core.config import settings
from app.models.usuario import Usuario
from app.routers.whatsapp.constantes import texto_cupo_wpp
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import _verificar_rate_limit_vinculacion
from app.routers.whatsapp.detectors import _debe_responder_no_registrado
from app.routers.whatsapp.extraccion_documento import extraer_movimientos_de_imagen
from app.routers.whatsapp.media import _descargar_medio_meta, _transcribir_audio
from app.services import whatsapp_service
from app.services.ai_service import obtener_categorias_permitidas
from app.services.evento_service import emitir_evento_actualizacion
from app.services.rate_limit_service import avisar_una_vez
from app.utils.fecha import TZ_ARGENTINA
from app.utils.telefono import normalizar_telefono_ar

logger = structlog.get_logger(__name__)


def procesar_vinculacion_o_desconocido(ctx: ContextoMensaje) -> None:
    """
    Gestiona la vinculación de cuentas para remitentes no registrados o la respuesta de cuenta no encontrada.
    Si procesa una vinculación o descarta el mensaje, marca ctx.terminado = True.
    """
    if ctx.msg_type == "text" and not ctx.usuario:
        tel_identificador = normalizar_telefono_ar(ctx.from_number) or ctx.from_number
        if not _verificar_rate_limit_vinculacion(tel_identificador, db=ctx.db):
            logger.warning(
                "whatsapp_rate_limit_vinculacion_superado",
                from_number=ctx.from_number,
            )
            ctx.terminado = True
            return

        texto_candidato = ctx.msg.get("text", {}).get("body", "").strip()
        logger.info(
            "whatsapp_webhook_mensaje_recibido",
            from_number=whatsapp_service._enmascarar_telefono(ctx.from_number),
            texto=texto_candidato,
            msg_type=ctx.msg_type,
        )
        codigo_vinc, entrada_vinc, es_vencido = whatsapp_service.buscar_codigo_vinculacion(texto_candidato)
        if codigo_vinc:
            if es_vencido or not entrada_vinc:
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number,
                    "El código venció. Pedí uno nuevo en miargentum.com",
                )
                ctx.terminado = True
                return

            whatsapp_service.consumir_codigo_vinculacion(codigo_vinc)

            tel_norm = normalizar_telefono_ar(ctx.from_number)
            tel_guardar = f"+{ctx.from_number.lstrip('+')}"

            try:
                uid_busqueda = UUID(str(entrada_vinc.usuario_id))
            except (ValueError, TypeError):
                uid_busqueda = entrada_vinc.usuario_id

            usuario_dueno = ctx.db.execute(
                select(Usuario).where(Usuario.id == uid_busqueda)
            ).scalar_one_or_none()

            if not usuario_dueno:
                logger.error("whatsapp_vinculacion_usuario_inexistente", usuario_id=entrada_vinc.usuario_id)
                ctx.terminado = True
                return

            otro_usuario = ctx.db.execute(
                select(Usuario).where(
                    (Usuario.telefono == tel_guardar)
                    | (Usuario.telefono == ctx.from_number)
                    | (Usuario.telefono_normalizado == tel_norm),
                    Usuario.id != usuario_dueno.id,
                )
            ).scalar_one_or_none()

            if otro_usuario:
                logger.warning(
                    "whatsapp_vinculacion_telefono_duplicado",
                    from_number=ctx.from_number,
                    dueno_actual=str(otro_usuario.id),
                )
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number,
                    "Ese número ya está conectado a otra cuenta de Argentum.",
                )
                ctx.terminado = True
                return

            tel_viejo = usuario_dueno.telefono
            if tel_viejo and usuario_dueno.telefono_verificado and normalizar_telefono_ar(tel_viejo) != tel_norm:
                try:
                    whatsapp_service.enviar_whatsapp(
                        tel_viejo,
                        "Este número se desconectó de tu cuenta porque conectaste "
                        "otro WhatsApp.\n"
                        "Si no fuiste vos, cambiá tu contraseña en miargentum.com",
                    )
                except Exception as e:
                    logger.warning("No se pudo enviar aviso de desvinculación a número anterior: %s", e)

            usuario_dueno.telefono = tel_guardar
            usuario_dueno.telefono_normalizado = tel_norm
            usuario_dueno.telefono_verificado = True

            emitir_evento_actualizacion(ctx.db, usuario_dueno.id, "usuario")
            ctx.db.commit()

            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "¡Listo, ya estamos conectados!\n"
                "Mandame tus gastos como se los contarías a un amigo: _almuerzo 3500_.\n"
                "También entiendo audios y fotos de tickets.\n"
                "Si me equivoco, decime _fue con Galicia_ o _borrá eso_.",
            )

            try:
                from app.services.email_service import enviar_email_telefono_vinculado
                enviar_email_telefono_vinculado(
                    destinatario=usuario_dueno.email,
                    telefono=tel_guardar,
                    nombre=usuario_dueno.nombre,
                )
            except Exception as e:
                logger.error("Error al enviar email de confirmación de vinculación: %s", e)

            logger.info("whatsapp_vinculacion_exitosa", usuario_id=str(usuario_dueno.id), telefono=whatsapp_service._enmascarar_telefono(ctx.from_number))
            ctx.usuario = usuario_dueno
            ctx.terminado = True
            return

    if not ctx.usuario:
        telefono_norm = normalizar_telefono_ar(ctx.from_number)
        debe_responder = _debe_responder_no_registrado(telefono_norm)
        logger.warning(
            "whatsapp_usuario_no_encontrado",
            telefono_ultimos_4=telefono_norm[-4:] if telefono_norm else None,
            respondido=debe_responder,
        )
        if debe_responder:
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No encontré tu cuenta. Creala en miargentum.com",
            )
        ctx.terminado = True
        return


TEXTO_PRESTAMO = (
    "Para anotar un préstamo, escribime el monto y las cuotas, así:\n"
    "_saqué un préstamo de 500000 en 12 cuotas_"
)


def _procesar_foto_entrada(
    ctx: ContextoMensaje,
    image_bytes: bytes | None,
    mime_type: str,
    caption: str,
    segundos_medianoche: int,
    t_media_start: float,
) -> None:
    """
    Ejecuta el flujo compartido para fotos y archivos de imagen:
    verifica cupo, invoca el lector de imágenes y traduce errores a mensajes fijos.
    """
    if not image_bytes:
        whatsapp_service.enviar_whatsapp(
            ctx.from_number, "No pude leer la foto. Escribime los datos."
        )
        ctx.terminado = True
        return

    from app.services.uso_ia_service import verificar_cupo_ia

    permitido, texto_cupo = verificar_cupo_ia(ctx.db, ctx.usuario, "archivo")
    if not permitido:
        texto_cupo = texto_cupo_wpp(texto_cupo, "archivo")
        id_usr = str(ctx.usuario.id) if ctx.usuario else ctx.from_number
        if avisar_una_vez("aviso_tope_ia", id_usr, segundos_medianoche):
            whatsapp_service.enviar_whatsapp(ctx.from_number, texto_cupo)
        if ctx.usuario:
            from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp

            nueva_conv = ConversacionWpp(
                usuario_id=ctx.usuario.id,
                wamid=ctx.wamid,
                mensaje_usuario=caption or "[Imagen]",
                tipo_mensaje=TipoMensajeWpp.IMAGEN,
                transcripcion=None,
                mensaje_bot=texto_cupo,
                intent_detectado="tope_superado",
                entidades={},
                accion_ejecutada=None,
                confianza=Decimal("1.000"),
                slot_filling_activo=False,
                slot_filling_estado=None,
            )
            ctx.db.add(nueva_conv)
            ctx.db.commit()
        ctx.terminado = True
        return

    nombre_usuario = (
        f"{ctx.usuario.nombre or ''} {ctx.usuario.apellido or ''}".strip()
        if ctx.usuario
        else ""
    )
    categorias_usuario = obtener_categorias_permitidas(ctx.db)
    resultado_extraccion, error_img = extraer_movimientos_de_imagen(
        image_bytes=image_bytes,
        mime_type=mime_type,
        nombre_usuario=nombre_usuario,
        categorias_usuario=categorias_usuario,
        usuario_id=ctx.usuario.id if ctx.usuario else None,
    )
    t_media_end = time.perf_counter()
    logger.info(
        "[LATENCIA][MEDIA-IMAGEN] Análisis GPT-4o Vision: %.2fs",
        t_media_end - t_media_start,
    )

    if error_img == "TAMANO_EXCEDIDO":
        whatsapp_service.enviar_whatsapp(
            ctx.from_number,
            "La foto es muy pesada (máximo 5 MB). Mandá una más liviana.",
        )
        ctx.terminado = True
        return

    if error_img == "RESUMEN_TARJETA":
        whatsapp_service.enviar_whatsapp(
            ctx.from_number,
            "El pago del resumen se carga en miargentum.com, no por acá.",
        )
        ctx.terminado = True
        return

    if error_img == "PRESTAMO":
        whatsapp_service.enviar_whatsapp(ctx.from_number, TEXTO_PRESTAMO)
        ctx.terminado = True
        return

    if error_img == "SIN_TOTAL":
        whatsapp_service.enviar_whatsapp(
            ctx.from_number,
            "No se ve el total en la foto. Mandame otra donde se vea, o escribime el gasto.",
        )
        ctx.terminado = True
        return

    if resultado_extraccion:
        ctx.extraccion = resultado_extraccion
        ctx.es_imagen = True
        ctx.caption_imagen = caption
        logger.info(
            "whatsapp_imagen_extraida_exitosamente",
            tipo=resultado_extraccion.documento_tipo,
            movimientos=len(resultado_extraccion.movimientos),
        )
        return

    whatsapp_service.enviar_whatsapp(
        ctx.from_number, "No pude leer la foto. Escribime los datos."
    )
    ctx.terminado = True


def procesar_entrada_medios_y_texto(ctx: ContextoMensaje) -> None:
    """
    Procesa el medio de entrada (texto, audio o imagen) y realiza las validaciones tempranas de longitud.
    Si ocurre un error o se excede el límite, envía la respuesta de fallback y marca ctx.terminado = True.
    """
    ahora_ar = datetime.now(TZ_ARGENTINA)
    medianoche_ar = (ahora_ar + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    segundos_medianoche = max(60, int((medianoche_ar - ahora_ar).total_seconds()))

    if ctx.msg_type == "text":
        ctx.mensaje_texto = ctx.msg.get("text", {}).get("body", "").strip()

    elif ctx.msg_type == "interactive":
        from app.routers.whatsapp.interactivos_entrada import (
            procesar_entrada_interactiva,
        )

        procesar_entrada_interactiva(ctx)
        if ctx.terminado:
            return

    elif ctx.msg_type == "audio":
        audio_obj = ctx.msg.get("audio", {})
        media_id = audio_obj.get("id")
        mime_type = audio_obj.get("mime_type", "audio/ogg")

        if media_id:
            from app.services.uso_ia_service import verificar_cupo_ia
            permitido, texto_cupo = verificar_cupo_ia(ctx.db, ctx.usuario, "audio")
            if not permitido:
                texto_cupo = texto_cupo_wpp(texto_cupo, "audio")
                id_usr = str(ctx.usuario.id) if ctx.usuario else ctx.from_number
                if avisar_una_vez("aviso_tope_ia", id_usr, segundos_medianoche):
                    whatsapp_service.enviar_whatsapp(ctx.from_number, texto_cupo)
                if ctx.usuario:
                    from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
                    nueva_conv = ConversacionWpp(
                        usuario_id=ctx.usuario.id,
                        wamid=ctx.wamid,
                        mensaje_usuario="[Audio]",
                        tipo_mensaje=TipoMensajeWpp.AUDIO,
                        transcripcion=None,
                        mensaje_bot=texto_cupo,
                        intent_detectado="tope_superado",
                        entidades={},
                        accion_ejecutada=None,
                        confianza=Decimal("1.000"),
                        slot_filling_activo=False,
                        slot_filling_estado=None,
                    )
                    ctx.db.add(nueva_conv)
                    ctx.db.commit()
                ctx.terminado = True
                return

            t_media_start = time.perf_counter()
            ctx.transcripcion, error_audio = _transcribir_audio(
                media_id,
                mime_type,
                duracion_maxima_segundos=120,
                usuario_id=ctx.usuario.id if ctx.usuario else None,
            )
            t_media_end = time.perf_counter()
            logger.info(
                "[LATENCIA][MEDIA-AUDIO] Transcripción Whisper: %.2fs",
                t_media_end - t_media_start,
            )

            if error_audio == "DURACION_EXCEDIDA":
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number,
                    "El audio es muy largo (máximo 2 minutos). Mandá uno más corto o escribime.",
                )
                ctx.terminado = True
                return

            if error_audio == "TAMANO_EXCEDIDO":
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number,
                    "El audio es muy pesado (máximo 8 MB). Mandá uno más corto o escribime.",
                )
                ctx.terminado = True
                return

            if ctx.transcripcion:
                ctx.mensaje_texto = ctx.transcripcion
                if settings.ENVIRONMENT == "production":
                    logger.info("Audio transcripto exitosamente (longitud: %d caracteres)", len(ctx.transcripcion))
                else:
                    logger.info("Audio transcripto: '%s'", ctx.transcripcion[:100])
            else:
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number, "No pude escuchar el audio. Escribime el gasto."
                )
                ctx.terminado = True
                return
        else:
            whatsapp_service.enviar_whatsapp(
                ctx.from_number, "No pude escuchar el audio. Escribime el gasto."
            )
            ctx.terminado = True
            return

    elif ctx.msg_type == "image":
        image_obj = ctx.msg.get("image", {})
        caption = image_obj.get("caption") or ""
        media_id = image_obj.get("id")
        mime_type = image_obj.get("mime_type", "image/jpeg")

        if media_id:
            t_media_start = time.perf_counter()
            image_bytes, mime = _descargar_medio_meta(media_id)
            _procesar_foto_entrada(
                ctx=ctx,
                image_bytes=image_bytes,
                mime_type=mime or mime_type,
                caption=caption,
                segundos_medianoche=segundos_medianoche,
                t_media_start=t_media_start,
            )
            if ctx.terminado:
                return
        else:
            whatsapp_service.enviar_whatsapp(
                ctx.from_number, "No pude leer la foto. Escribime los datos."
            )
            ctx.terminado = True
            return

    elif ctx.msg_type == "document":
        from app.routers.whatsapp.extraccion_documento import (
            extraer_movimientos_de_imagen as _extraer_imagen_pdf,
            extraer_movimientos_de_texto_pdf,
        )
        from app.routers.whatsapp.imagen_documento import paginas_pdf_a_imagenes
        from app.routers.whatsapp.media import descargar_documento_meta
        from app.routers.whatsapp.pdf_documento import (
            leer_texto_pdf,
            verificar_extraccion_contra_texto,
        )

        doc_obj = ctx.msg.get("document", {})
        caption = doc_obj.get("caption") or ""
        ctx.caption_imagen = caption
        media_id = doc_obj.get("id")
        mime_type = doc_obj.get("mime_type") or ""
        filename = doc_obj.get("filename") or ""

        mime_lower = mime_type.lower()
        nombre_lower = filename.lower()
        es_mime_pdf = (mime_lower == "application/pdf") or mime_lower.startswith("application/pdf;")
        es_nombre_pdf = nombre_lower.endswith(".pdf")
        es_pdf = es_mime_pdf or es_nombre_pdf

        exts_imagen = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")
        es_doc_imagen = (not es_pdf) and (
            mime_lower.startswith("image/") or nombre_lower.endswith(exts_imagen)
        )

        if es_doc_imagen:
            if not media_id:
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number, "No pude leer la foto. Escribime los datos."
                )
                ctx.terminado = True
                return

            t_media_start = time.perf_counter()
            img_bytes, mime_desc, error_descarga = descargar_documento_meta(
                media_id=media_id,
                max_bytes=10 * 1024 * 1024,
            )
            if error_descarga == "TAMANO_EXCEDIDO":
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number,
                    "La foto es muy pesada (máximo 5 MB). Mandá una más liviana.",
                )
                ctx.terminado = True
                return
            if error_descarga or not img_bytes:
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number, "No pude leer la foto. Escribime los datos."
                )
                ctx.terminado = True
                return

            _procesar_foto_entrada(
                ctx=ctx,
                image_bytes=img_bytes,
                mime_type=mime_desc or mime_type or "image/jpeg",
                caption=caption,
                segundos_medianoche=segundos_medianoche,
                t_media_start=t_media_start,
            )
            return

        if not es_pdf:
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "Por ahora leo comprobantes en PDF o en foto. Mandame el PDF o una captura.",
            )
            ctx.terminado = True
            return

        if not media_id:
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No pude leer el PDF. Mandame una captura o los datos en texto.",
            )
            ctx.terminado = True
            return

        pdf_bytes, mime_desc, error_descarga = descargar_documento_meta(
            media_id=media_id,
            max_bytes=10 * 1024 * 1024,
        )
        if error_descarga == "TAMANO_EXCEDIDO":
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "El PDF es muy pesado (máximo 10 MB). Mandame una captura de la factura.",
            )
            ctx.terminado = True
            return
        elif error_descarga or not pdf_bytes:
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No pude leer el PDF. Mandame una captura o los datos en texto.",
            )
            ctx.terminado = True
            return

        texto_pdf, error_pdf = leer_texto_pdf(pdf_bytes, max_paginas=6)
        es_pdf_escaneado = error_pdf == "SIN_TEXTO"
        if error_pdf == "DEMASIADAS_PAGINAS":
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "El PDF tiene más de 6 páginas. Mandame solo la página con el total o una captura.",
            )
            ctx.terminado = True
            return
        elif error_pdf == "PDF_CON_CLAVE":
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "Ese PDF tiene contraseña y no lo puedo abrir. Mandame una captura.",
            )
            ctx.terminado = True
            return
        elif not es_pdf_escaneado and (error_pdf or not texto_pdf):
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No pude leer el PDF. Mandame una captura o los datos en texto.",
            )
            ctx.terminado = True
            return

        from app.services.uso_ia_service import verificar_cupo_ia
        permitido, texto_cupo = verificar_cupo_ia(ctx.db, ctx.usuario, "archivo")
        if not permitido:
            texto_cupo = texto_cupo_wpp(texto_cupo, "archivo")
            id_usr = str(ctx.usuario.id) if ctx.usuario else ctx.from_number
            if avisar_una_vez("aviso_tope_ia", id_usr, segundos_medianoche):
                whatsapp_service.enviar_whatsapp(ctx.from_number, texto_cupo)
            if ctx.usuario:
                from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
                nueva_conv = ConversacionWpp(
                    usuario_id=ctx.usuario.id,
                    wamid=ctx.wamid,
                    mensaje_usuario=caption or "[Documento]",
                    tipo_mensaje=TipoMensajeWpp.IMAGEN,
                    transcripcion=None,
                    mensaje_bot=texto_cupo,
                    intent_detectado="tope_superado",
                    entidades={},
                    accion_ejecutada=None,
                    confianza=Decimal("1.000"),
                    slot_filling_activo=False,
                    slot_filling_estado=None,
                )
                ctx.db.add(nueva_conv)
                ctx.db.commit()
            ctx.terminado = True
            return

        nombre_usuario = f"{ctx.usuario.nombre or ''} {ctx.usuario.apellido or ''}".strip() if ctx.usuario else ""
        categorias_usuario = obtener_categorias_permitidas(ctx.db)
        if es_pdf_escaneado:
            paginas_imgs = paginas_pdf_a_imagenes(pdf_bytes)
            if not paginas_imgs:
                whatsapp_service.enviar_whatsapp(
                    ctx.from_number,
                    "No pude leer el PDF. Mandame una captura o los datos en texto.",
                )
                ctx.terminado = True
                return
            resultado_extraccion, error_ext = _extraer_imagen_pdf(
                paginas_imgs[0],
                "image/jpeg",
                nombre_usuario=nombre_usuario,
                categorias_usuario=categorias_usuario,
                usuario_id=ctx.usuario.id if ctx.usuario else None,
                imagenes_extra=paginas_imgs[1:] or None,
            )
        else:
            resultado_extraccion, error_ext = extraer_movimientos_de_texto_pdf(
                texto=texto_pdf,
                nombre_usuario=nombre_usuario,
                categorias_usuario=categorias_usuario,
                usuario_id=ctx.usuario.id if ctx.usuario else None,
            )

        if error_ext == "RESUMEN_TARJETA":
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "El pago del resumen se carga en miargentum.com, no por acá.",
            )
            ctx.terminado = True
            return

        if error_ext == "PRESTAMO":
            whatsapp_service.enviar_whatsapp(ctx.from_number, TEXTO_PRESTAMO)
            ctx.terminado = True
            return

        if error_ext == "SIN_TOTAL":
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No encontré el total en el PDF. Escribime el gasto.",
            )
            ctx.terminado = True
            return

        if not resultado_extraccion:
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No pude leer el PDF. Mandame una captura o los datos en texto.",
            )
            ctx.terminado = True
            return

        if not es_pdf_escaneado and not verificar_extraccion_contra_texto(resultado_extraccion, texto_pdf):
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No pude confirmar el monto o el vencimiento en el PDF. Mandame una captura.",
            )
            ctx.terminado = True
            return

        ctx.extraccion = resultado_extraccion
        ctx.es_imagen = True
        ctx.es_pdf = True
        logger.info(
            "whatsapp_pdf_extraido_exitosamente",
            tipo=resultado_extraccion.documento_tipo,
            movimientos=len(resultado_extraccion.movimientos),
        )

    # Si hay extracción estructurada, no se aplican los chequeos de texto vacío o 1500 caracteres
    if ctx.extraccion is None:
        if not ctx.mensaje_texto:
            whatsapp_service.marcar_lista_ayuda()
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "No te entendí. Probá así: _gasté 5000 en el kiosco_ o "
                "_cuánta plata tengo_.",
            )
            ctx.terminado = True
            return

        if len(ctx.mensaje_texto) > 1500:
            logger.warning(
                "whatsapp_texto_limite_caracteres_superado",
                longitud=len(ctx.mensaje_texto),
            )
            whatsapp_service.enviar_whatsapp(
                ctx.from_number,
                "El mensaje es muy largo (máximo 1.500 caracteres). "
                "Mandámelo más corto.",
            )
            ctx.terminado = True
            return
