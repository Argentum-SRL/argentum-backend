"""
Etapa de despacho por intent, ejecución, registro y respuesta para WhatsApp:
1. Enriquecimiento de consultas e intención aportar_meta.
2. Ejecución del intent detectado (_ejecutar_intent).
3. Creación y guardado de la fila en conversaciones_wpp.
4. Registro directo si corresponde (_registrar_directo_si_corresponde).
5. Envío saliente del mensaje de respuesta vía whatsapp_service.enviar_whatsapp y registro de métricas de latencia.
"""
from __future__ import annotations

from decimal import Decimal
import time
import structlog

from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.routers.whatsapp.confirmaciones import _ejecutar_intent
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import (
    _buscar_meta_activa_por_nombre,
    _obtener_billeteras_activas,
)
from app.routers.whatsapp.enriquecedores import enriquecer_respuesta_por_intent
from app.routers.whatsapp.registro import _registrar_directo_si_corresponde
from app.routers.whatsapp.resolvers_cascada import (
    _generar_menu_billeteras,
    ids_opciones_menu,
    resolver_billetera_cascada,
)
from app.routers.whatsapp.verificacion_texto_ia import (
    TEXTO_IA_NO_VERIFICADO,
    TextoIA,
    verificar_texto_ia,
)
from app.utils.formato import formatear_monto

logger = structlog.get_logger(__name__)


def _metricas_respuesta(ctx: ContextoMensaje, resultado_ia: dict) -> tuple[int, bool]:
    """
    Devuelve (tiempo_respuesta_ms, error_ia) a partir del contexto y el resultado de la IA.
    """
    return (int((time.perf_counter() - ctx.t_inicio) * 1000), bool(resultado_ia.get("error")))


def procesar_despacho_y_respuesta(ctx: ContextoMensaje) -> None:
    """
    Despacha la ejecución del intent, guarda la conversación, evalúa el registro directo y envía la respuesta final.
    """
    resultado_ia = ctx.resultado_ia or {}
    mensaje_texto = ctx.mensaje_texto
    usuario = ctx.usuario
    db = ctx.db
    wamid = ctx.wamid
    es_imagen = ctx.es_imagen
    caption_imagen = ctx.caption_imagen
    transcripcion = ctx.transcripcion
    es_credito = ctx.es_credito
    aviso_cambio_tema = ctx.aviso_cambio_tema
    aviso_montos_faltantes = ctx.aviso_montos_faltantes

    # Enriquecer respuesta con datos reales para intents de consulta
    intent_detectado = resultado_ia.get("intent")
    intent_detectado = enriquecer_respuesta_por_intent(
        intent_detectado, resultado_ia, mensaje_texto, usuario, db
    )

    if intent_detectado == "aportar_meta":
        entidades_ia = resultado_ia.get("entidades") or {}
        monto_ia = entidades_ia.get("monto")
        meta_ia = entidades_ia.get("meta") or entidades_ia.get("descripcion")
        bill_ia = entidades_ia.get("billetera_origen") or entidades_ia.get("billetera")
        monto_val = Decimal(str(monto_ia)) if monto_ia else None
        meta_obj, estado_meta, cands = _buscar_meta_activa_por_nombre(usuario.id, meta_ia, db)
        if estado_meta == "no_metas":
            resultado_ia["respuesta_usuario"] = "No tenés metas activas."
            resultado_ia["slot_filling"] = False
        elif estado_meta == "no_encontrada":
            nombre_disp = meta_ia or "esa"
            resultado_ia["respuesta_usuario"] = (
                f"No encontré la meta {nombre_disp}. "
                "Preguntame _mis metas_ para verlas."
            )
            resultado_ia["slot_filling"] = False
        elif estado_meta == "ambigua":
            lineas_amb = ["¿A cuál meta?"] + [
                f"{i}. {m.nombre}" for i, m in enumerate(cands, 1)
            ]
            resultado_ia["respuesta_usuario"] = "\n".join(lineas_amb)
            resultado_ia["slot_filling"] = True
            resultado_ia["entidades"]["intent_origen"] = "aportar_meta"
            ids_metas = [str(m.id) for m in cands]
            resultado_ia["entidades"]["meta_ambigua_cands"] = ids_metas
            resultado_ia["entidades"]["opciones_menu_ids"] = ids_metas
            if monto_val:
                resultado_ia["entidades"]["monto"] = float(monto_val)
        elif meta_obj and monto_val:
            bills_mon = _obtener_billeteras_activas(usuario.id, db, moneda=meta_obj.moneda)
            billetera_obj = None
            if bill_ia:
                billetera_obj, _ = resolver_billetera_cascada(bill_ia, bills_mon)
            if not billetera_obj:
                billetera_obj = next((b for b in bills_mon if b.es_principal), None) or (
                    bills_mon[0] if len(bills_mon) == 1 else None
                )
            if not billetera_obj:
                enc = f"¿De qué cuenta sale el aporte a {meta_obj.nombre}?"
                resultado_ia["respuesta_usuario"] = _generar_menu_billeteras(
                    bills_mon, tipo="egreso", encabezado=enc
                )
                resultado_ia["entidades"] = {
                    "intent_origen": "aportar_meta",
                    "meta_id": str(meta_obj.id),
                    "meta_nombre": meta_obj.nombre,
                    "monto": float(monto_val),
                    "moneda": meta_obj.moneda.value,
                    "opciones_menu_ids": ids_opciones_menu(bills_mon),
                }
                resultado_ia["slot_filling"] = True
            elif billetera_obj.saldo_actual < monto_val:
                monto_disp = formatear_monto(
                    float(billetera_obj.saldo_actual),
                    billetera_obj.moneda,
                    con_decimales=False,
                )
                resultado_ia["respuesta_usuario"] = (
                    f"No te alcanza: {billetera_obj.nombre} tiene {monto_disp}. "
                    "Elegí otra cuenta o un monto menor."
                )
                resultado_ia["slot_filling"] = False
            else:
                monto_fmt = formatear_monto(
                    float(monto_val), meta_obj.moneda, con_decimales=False
                )
                resultado_ia["respuesta_usuario"] = (
                    f"¿Aporto {monto_fmt} a tu meta {meta_obj.nombre} "
                    f"desde {billetera_obj.nombre}?"
                )
                resultado_ia["entidades"] = {
                    "meta_id": str(meta_obj.id),
                    "meta_nombre": meta_obj.nombre,
                    "billetera_id": str(billetera_obj.id),
                    "billetera_nombre": billetera_obj.nombre,
                    "monto": float(monto_val),
                    "moneda": meta_obj.moneda.value,
                }
                resultado_ia["slot_filling"] = False

    transaccion_id = _ejecutar_intent(resultado_ia, usuario, db)

    # Si se confirmó o intentó confirmar, usar el mensaje del gestor de confirmación
    if intent_detectado == "confirmar" and resultado_ia.get("_mensaje_confirmacion_directo"):
        resultado_ia["respuesta_usuario"] = resultado_ia["_mensaje_confirmacion_directo"]

    # Si se canceló, asegurar tono rioplatense
    if intent_detectado == "cancelar":
        resultado_ia["respuesta_usuario"] = "Listo, cancelado."

    # Si hubo descarte por cambio de tema, anteponer aviso en una línea (Decisión 3)
    if aviso_cambio_tema and resultado_ia.get("respuesta_usuario"):
        resp_actual = resultado_ia["respuesta_usuario"]
        if resp_actual.startswith("¿"):
            texto_cambio = f"{aviso_cambio_tema}\n\n{resp_actual}"
        else:
            texto_cambio = f"{aviso_cambio_tema}\n{resp_actual}"
        if isinstance(resp_actual, TextoIA):
            resultado_ia["respuesta_usuario"] = TextoIA(texto_cambio)
        else:
            resultado_ia["respuesta_usuario"] = texto_cambio

    slot_activo = resultado_ia.get("slot_filling", False)
    confianza_val = resultado_ia.get("confianza", 0.0)
    try:
        confianza_float = max(0.0, min(1.0, float(confianza_val)))
        confianza_dec = Decimal(f"{confianza_float:.3f}")
    except (ValueError, TypeError):
        confianza_dec = Decimal("0.000")

    if es_imagen:
        tipo_msg_guardar = TipoMensajeWpp.IMAGEN
        mensaje_usuario_guardar = caption_imagen
        if ctx.extraccion is not None:
            cant_movs = len(ctx.extraccion.movimientos)
            mov_txt = "1 movimiento" if cant_movs == 1 else f"{cant_movs} movimientos"
            transcripcion_guardar = f"Imagen: {ctx.extraccion.documento_tipo}, {mov_txt}"
        else:
            transcripcion_guardar = mensaje_texto
        if isinstance(resultado_ia.get("entidades"), dict):
            resultado_ia["entidades"]["origen_imagen"] = True
    elif transcripcion:
        tipo_msg_guardar = TipoMensajeWpp.AUDIO
        mensaje_usuario_guardar = transcripcion
        transcripcion_guardar = transcripcion
    else:
        tipo_msg_guardar = TipoMensajeWpp.TEXTO
        mensaje_usuario_guardar = mensaje_texto
        transcripcion_guardar = None

    # Verificación de números en textos generados por la IA antes de persistir y enviar (Decisión 4)
    if "respuesta_usuario" in resultado_ia:
        era_texto_ia = isinstance(resultado_ia["respuesta_usuario"], TextoIA)
        verificado = verificar_texto_ia(
            resultado_ia["respuesta_usuario"],
            mensaje_texto,
            intent=intent_detectado,
        )
        if era_texto_ia and verificado != TEXTO_IA_NO_VERIFICADO:
            resultado_ia["respuesta_usuario"] = TextoIA(verificado)
        else:
            resultado_ia["respuesta_usuario"] = verificado

    tiempo_ms, hub_error = _metricas_respuesta(ctx, resultado_ia)
    nueva_conv = ConversacionWpp(
        usuario_id=usuario.id,
        wamid=wamid,
        mensaje_usuario=mensaje_usuario_guardar,
        tipo_mensaje=tipo_msg_guardar,
        transcripcion=transcripcion_guardar,
        mensaje_bot=resultado_ia["respuesta_usuario"],
        intent_detectado=resultado_ia.get("intent"),
        entidades=resultado_ia.get("entidades"),
        accion_ejecutada=str(transaccion_id) if transaccion_id else None,
        confianza=confianza_dec,
        slot_filling_activo=slot_activo,
        slot_filling_estado=resultado_ia.get("entidades") if slot_activo else None,
        tiempo_respuesta_ms=tiempo_ms,
        error_ia=hub_error,
    )
    db.add(nueva_conv)
    db.flush()

    es_dup = bool(resultado_ia.get("intent") in ("verificar_duplicado", "verificar_lote_duplicado", "verificar_duplicado_suscripcion"))
    asumio_ppal = bool(resultado_ia.get("_asumio_principal", False))
    registrado_dir, msg_dir = _registrar_directo_si_corresponde(
        usuario,
        db,
        nueva_conv,
        es_credito=es_credito,
        es_imagen=es_imagen,
        es_duplicado=es_dup,
        se_asumio_principal=asumio_ppal,
    )
    if registrado_dir or nueva_conv.accion_ejecutada == "error":
        resultado_ia["respuesta_usuario"] = msg_dir
    else:
        db.commit()

    if aviso_montos_faltantes and aviso_montos_faltantes not in resultado_ia["respuesta_usuario"]:
        con_aviso = f"{resultado_ia['respuesta_usuario']}\n{aviso_montos_faltantes}"
        if isinstance(resultado_ia["respuesta_usuario"], TextoIA):
            resultado_ia["respuesta_usuario"] = TextoIA(con_aviso)
        else:
            resultado_ia["respuesta_usuario"] = con_aviso
        nueva_conv.mensaje_bot = resultado_ia["respuesta_usuario"]
        db.flush()
        db.commit()
