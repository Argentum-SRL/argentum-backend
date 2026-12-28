"""Handlers de menús y desambiguación para WhatsApp (número aislado, tarjetas, cuotas, billeteras, slot filling)."""
from __future__ import annotations

from decimal import Decimal
import re
from uuid import UUID
from sqlalchemy.orm import Session
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.tarjeta_credito import TarjetaCredito
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.cuentas_wpp import cuenta_para_suscripcion, nombre_wpp
from app.routers.whatsapp.db_lookups import (
    _buscar_slot_filling_activo,
    _buscar_suscripcion_cobrada_periodo_actual,
    _buscar_transaccion_duplicada_reciente,
    _obtener_billeteras_activas,
    _obtener_tarjetas_activas,
    _resolver_categoria_y_subcategoria,
)
from app.routers.whatsapp.resolvers_cascada import (
    _detectar_duplicados_en_lote,
    _generar_menu_billeteras,
    _generar_menu_tarjetas,
    _opciones_mostradas,
    ids_opciones_menu,
    resolver_billetera_cascada,
)
from app.routers.whatsapp.detectors import (
    _es_cancelacion,
    _es_confirmacion,
    _es_pregunta_billetera,
    _es_confirmacion_gasto_aparte,
    _es_confirmacion_lote_ambos,
    _es_confirmacion_lote_uno_solo,
    _es_confirmacion_nuevo_movimiento,
    _es_descarte_duplicado,
)
from app.routers.whatsapp import lote_tarjeta_wpp, respuesta_tarjeta_wpp
from app.routers.whatsapp.parsers import (
    _nombre_corto_categoria,
    _resolver_y_validar_fecha,
    _resolver_fecha_transaccion,
    _extraer_frecuencia_mencionada,
)
from app.services import calendario_tarjeta_service, suscripcion_service, whatsapp_service
from app.core.catalogo_categorias import ARBOL_CATEGORIAS
from app.core.catalogo_suscripciones import buscar_servicio_por_texto
from app.core.reglas_texto_wpp import ejemplo_wpp
from app.utils.fecha import TZ_ARGENTINA, hoy_argentina
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto


def _categoria_servicio_catalogo(servicio: str | None) -> str | None:
    """Devuelve 'Categoria > Subcategoria' si la descripción del catálogo nombra al servicio."""
    serv_norm = normalizar_texto(servicio)
    if not serv_norm:
        return None
    patron = re.compile(rf"(?<!\w){re.escape(serv_norm)}(?!\w)")
    for cat in ARBOL_CATEGORIAS:
        if cat.tipo != "egreso":
            continue
        for sub in cat.subcategorias:
            desc_norm = normalizar_texto(sub.descripcion)
            if desc_norm and patron.search(desc_norm):
                return f"{cat.nombre} > {sub.nombre}"
    return None


def manejar_numero_aislado(
    mensaje_texto: str,
    usuario: Usuario,
    db: Session,
    from_number: str,
    wamid: str | None = None,
    conv_activa: ConversacionWpp | None = None,
    estado_previo: dict | None = None,
) -> bool:
    """
    Si el mensaje es únicamente un número sin pregunta pendiente (sin slot filling activo ni estado previo).
    """
    if not (mensaje_texto.strip().isdigit() and not (conv_activa and conv_activa.slot_filling_activo) and not estado_previo):
        return False

    ex_num = ejemplo_wpp("5000 kiosco")
    msg_numero_suelto = f"Mandaste solo un número. Decime en qué, por ejemplo: {ex_num}."
    whatsapp_service.enviar_whatsapp(from_number, msg_numero_suelto)
    nueva_conv = ConversacionWpp(
        usuario_id=usuario.id,
        wamid=wamid,
        mensaje_usuario=mensaje_texto,
        tipo_mensaje=TipoMensajeWpp.TEXTO,
        transcripcion=None,
        mensaje_bot=msg_numero_suelto,
        intent_detectado="desconocido",
        entidades={},
        accion_ejecutada=None,
        confianza=Decimal("1.000"),
        slot_filling_activo=False,
        slot_filling_estado=None,
    )
    db.add(nueva_conv)
    db.commit()
    return True


def _manejar_billetera_o_tarjeta(
    mensaje_texto: str,
    usuario: Usuario,
    db: Session,
    from_number: str,
    wamid: str | None,
    conv_activa: ConversacionWpp,
) -> bool:
    """Resuelve '¿Fue con la cuenta o con la tarjeta?' (1=Cuenta, 2=Tarjeta)."""
    from app.routers.whatsapp.propuestas import (
        _construir_propuesta_credito,
        _construir_propuesta_transaccion,
    )
    from app.routers.whatsapp.registro import _registrar_directo_si_corresponde

    estado_prev = dict(conv_activa.slot_filling_estado or {})
    opciones = list(estado_prev.get("opciones_menu_ids") or [])
    mensaje_limpio = mensaje_texto.strip()
    m_norm = normalizar_texto(mensaje_limpio)

    indice = None
    if mensaje_limpio.isdigit():
        num = int(mensaje_limpio)
        if num in (1, 2):
            indice = num - 1
        else:
            whatsapp_service.enviar_whatsapp(
                from_number,
                "Ese número no está en la lista. Elegí del 1 al 2.",
            )
            return True
    elif any(w in m_norm for w in ("cuenta", "debito", "débito")):
        indice = 0
    elif any(w in m_norm for w in ("tarjeta", "credito", "crédito")):
        indice = 1
    else:
        return False

    opcion = opciones[indice] if indice < len(opciones) else (
        "billetera:" if indice == 0 else "tarjeta:"
    )
    tipo_op, _, id_str = opcion.partition(":")
    estado_prev.pop("opciones_menu_ids", None)
    estado_prev["datos_faltantes"] = [
        d for d in estado_prev.get("datos_faltantes", []) if d != "billetera_o_tarjeta"
    ]

    if tipo_op == "billetera":
        tipo_mov = estado_prev.get("tipo", "egreso")
        mon_str = estado_prev.get("moneda", "ARS")
        mon_sel = Moneda.USD if mon_str == "USD" else Moneda.ARS
        bills = _obtener_billeteras_activas(usuario.id, db, moneda=mon_sel)
        b_elegida = next((b for b in bills if str(b.id) == id_str), None)
        if b_elegida is None:
            menu = _generar_menu_billeteras(
                bills, tipo=tipo_mov, encabezado="No encontré esa cuenta. Elegí una:"
            )
            clave_b = "billetera_destino" if tipo_mov == "ingreso" else "billetera_origen"
            conv_activa.slot_filling_estado = {
                **estado_prev,
                "datos_faltantes": [clave_b],
                "opciones_menu_ids": ids_opciones_menu(bills),
            }
            db.commit()
            whatsapp_service.enviar_whatsapp(from_number, menu)
            return True
        clave_b = "billetera_destino" if tipo_mov == "ingreso" else "billetera_origen"
        clave_o = "billetera_origen" if tipo_mov == "ingreso" else "billetera_destino"
        orig_txt = estado_prev.get("mensaje_original") or (
            conv_activa.transcripcion
            if conv_activa.tipo_mensaje == TipoMensajeWpp.AUDIO
            and conv_activa.transcripcion
            else conv_activa.mensaje_usuario
        )
        if orig_txt:
            estado_prev["mensaje_original"] = orig_txt
        estado_prev[clave_b] = nombre_wpp(b_elegida)
        estado_prev.pop(clave_o, None)
        conv_activa.slot_filling_activo = False
        db.flush()
        prop_msg = _construir_propuesta_transaccion(
            estado_prev,
            nombre_wpp(b_elegida),
            se_asumio_principal=False,
            billetera_moneda=b_elegida.moneda,
            db=db,
            usuario_id=usuario.id,
        )
        nueva_conv = ConversacionWpp(
            usuario_id=usuario.id,
            wamid=wamid,
            mensaje_usuario=mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=prop_msg,
            intent_detectado="registrar_transaccion",
            entidades=estado_prev,
            accion_ejecutada=None,
            confianza=Decimal("1.000"),
            slot_filling_activo=False,
            slot_filling_estado=None,
        )
        db.add(nueva_conv)
        db.flush()
        es_img = bool(estado_prev.get("origen_imagen") or estado_prev.get("es_imagen"))
        reg_dir, resp_dir = _registrar_directo_si_corresponde(
            usuario,
            db,
            nueva_conv,
            es_credito=False,
            es_imagen=es_img,
            es_duplicado=False,
            se_asumio_principal=False,
        )
        if not reg_dir and nueva_conv.accion_ejecutada != "error":
            db.commit()
        whatsapp_service.enviar_whatsapp(from_number, resp_dir)
        return True

    tarjetas_activas = _obtener_tarjetas_activas(usuario.id, db)
    t_elegida = next((t for t in tarjetas_activas if str(t.id) == id_str), None)
    if t_elegida is None:
        menu = _generar_menu_tarjetas(
            tarjetas_activas, encabezado="No encontré esa tarjeta. Elegí una:"
        )
        conv_activa.slot_filling_estado = {
            **estado_prev,
            "datos_faltantes": ["tarjeta"],
            "opciones_menu_ids": ids_opciones_menu(tarjetas_activas),
        }
        db.commit()
        whatsapp_service.enviar_whatsapp(from_number, menu)
        return True

    cant_c = int(estado_prev.get("cantidad_cuotas") or 1)
    monto_tot = Decimal(str(estado_prev.get("monto_total", estado_prev["monto"])))
    monto_c = Decimal(str(estado_prev.get("monto_cuota", monto_tot / Decimal(str(cant_c)))))
    fecha_obj, _ = _resolver_y_validar_fecha(estado_prev.get("fecha"))
    _, primer_v = calendario_tarjeta_service.resumen_de_compra(
        t_elegida, fecha_obj, proximo_resumen=False
    )
    estado_prev["tarjeta_id"] = str(t_elegida.id)
    estado_prev["tarjeta_nombre"] = t_elegida.nombre
    estado_prev["tarjeta_billetera_id"] = str(t_elegida.billetera_id)
    estado_prev["cantidad_cuotas"] = cant_c
    estado_prev["monto_cuota"] = float(monto_c)
    estado_prev["monto_total"] = float(monto_tot)
    estado_prev["monto"] = float(monto_tot)
    conv_activa.slot_filling_activo = False
    db.flush()
    prop_msg = _construir_propuesta_credito(
        estado_prev,
        t_elegida,
        cant_c,
        monto_c,
        monto_tot,
        primer_v,
        se_asumio_tarjeta=False,
        db=db,
        usuario_id=usuario.id,
    )
    nueva_conv = ConversacionWpp(
        usuario_id=usuario.id,
        wamid=wamid,
        mensaje_usuario=mensaje_texto,
        tipo_mensaje=TipoMensajeWpp.TEXTO,
        transcripcion=None,
        mensaje_bot=prop_msg,
        intent_detectado="registrar_transaccion",
        entidades=estado_prev,
        accion_ejecutada=None,
        confianza=Decimal("1.000"),
        slot_filling_activo=False,
        slot_filling_estado=None,
    )
    db.add(nueva_conv)
    db.commit()
    whatsapp_service.enviar_whatsapp(from_number, prop_msg)
    return True


def _contestar_que_no_fue_con_esa(
    dicho: respuesta_tarjeta_wpp.ConQuePago, mensaje: str, usuario: Usuario, db: Session,
    from_number: str, wamid: str | None, conv_activa: ConversacionWpp, quedan: list[TarjetaCredito],
) -> bool:
    """A la pregunta de la tarjeta contestó una cuenta, "con ninguna" o "con esa no"."""
    estado = dict(conv_activa.slot_filling_estado or {})
    cuentas = respuesta_tarjeta_wpp.cuentas_nombradas(dicho.resto, usuario.id, db, estado)
    if quedan and not dicho.sin_tarjeta and not cuentas:  # "no tengo la amex": se ofrecen las otras
        menu = _generar_menu_tarjetas(quedan)
        conv_activa.slot_filling_estado = {**estado, "opciones_menu_ids": ids_opciones_menu(quedan)}
        db.commit()
        whatsapp_service.enviar_whatsapp(from_number, menu)
        return True
    if estado.get("tipo_flujo") == lote_tarjeta_wpp.TIPO_FLUJO:
        return lote_tarjeta_wpp.continuar(
            lote_tarjeta_wpp.eleccion_de_cuenta(cuentas), mensaje, usuario, db, from_number, wamid, conv_activa
        )
    return respuesta_tarjeta_wpp.pasar_a_cuenta(
        estado, cuentas, mensaje, usuario, db, from_number, wamid, conv_activa
    )


def manejar_menu_tarjeta(mensaje_texto: str, usuario: Usuario, db: Session, from_number: str, wamid: str | None=None, conv_activa: ConversacionWpp | None=None) -> bool:
    """Maneja la selección de tarjeta de crédito durante el slot filling de un gasto.
Si no aplica, retorna False. Si aplica, persiste ConversacionWpp, envía la respuesta y retorna True."""
    if not (conv_activa and conv_activa.slot_filling_estado):
        return False
    datos_falt = conv_activa.slot_filling_estado.get("datos_faltantes", [])
    if "billetera_o_tarjeta" in datos_falt:
        return _manejar_billetera_o_tarjeta(
            mensaje_texto, usuario, db, from_number, wamid, conv_activa
        )
    if not any("tarjeta" in d for d in datos_falt):
        return False
    from app.routers.whatsapp.propuestas import _construir_propuesta_credito
    estado_prev_tarj = dict(conv_activa.slot_filling_estado)
    tarjetas_activas = _obtener_tarjetas_activas(usuario.id, db)
    tarjetas_por_id = {str(t.id): t for t in tarjetas_activas}
    # Aceptamos opciones_menu_ids (nuevo) y candidatas_tarjetas_ids (estado previo en prod)
    opciones_ids = estado_prev_tarj.get("opciones_menu_ids")
    if opciones_ids is None:
        cands_viejas = estado_prev_tarj.get("candidatas_tarjetas_ids")
        if cands_viejas:
            opciones_ids = _opciones_mostradas(list(cands_viejas))
    if opciones_ids:
        lista_ids = [str(cid) for cid in opciones_ids]
        tarjetas_en_menu = [
            tarjetas_por_id[cid] for cid in lista_ids if cid in tarjetas_por_id
        ]
    else:
        tarjetas_en_menu = _opciones_mostradas(tarjetas_activas)
        lista_ids = [str(t.id) for t in tarjetas_en_menu]
    mensaje_limpio = mensaje_texto.strip()
    tarjeta_elegida = None
    es_sel = False
    if mensaje_limpio.isdigit() and len(mensaje_limpio) < 4:  # con 4 es la terminación de la tarjeta
        num = int(mensaje_limpio)
        n_opciones = len(lista_ids)
        if 1 <= num <= n_opciones:
            tid = lista_ids[num - 1]
            tarjeta_elegida = tarjetas_por_id.get(tid)
            if tarjeta_elegida is None:
                menu = _generar_menu_tarjetas(
                    tarjetas_activas,
                    encabezado="No encontré esa tarjeta. Elegí una:",
                )
                nuevo_est = {
                    **estado_prev_tarj,
                    "opciones_menu_ids": ids_opciones_menu(tarjetas_activas),
                }
                nuevo_est.pop("candidatas_tarjetas_ids", None)
                conv_activa.slot_filling_estado = nuevo_est
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, menu)
                return True
            es_sel = True
        else:
            whatsapp_service.enviar_whatsapp(
                from_number,
                f"Ese número no está en la lista. Elegí del 1 al {n_opciones}.",
            )
            return True
    else:
        dicho, t_match, cands = respuesta_tarjeta_wpp.elegir_tarjeta(
            mensaje_limpio, tarjetas_en_menu, tarjetas_activas
        )
        if not cands and (dicho.sin_tarjeta or dicho.excluidas):
            return _contestar_que_no_fue_con_esa(
                dicho, mensaje_texto, usuario, db, from_number, wamid, conv_activa,
                [t for t in (tarjetas_en_menu or tarjetas_activas) if t not in dicho.excluidas],
            )
        if not t_match and not cands:
            cuentas = respuesta_tarjeta_wpp.cuentas_nombradas(
                dicho.resto, usuario.id, db, estado_prev_tarj
            )
            if cuentas:  # "con mercado pago": es una cuenta
                dicho.sin_tarjeta = True
                return _contestar_que_no_fue_con_esa(
                    dicho, mensaje_texto, usuario, db, from_number, wamid, conv_activa, []
                )
        if t_match:
            tarjeta_elegida = t_match
            es_sel = True
        elif len(cands) > 1:
            menu = _generar_menu_tarjetas(cands, encabezado="¿Con qué tarjeta fue?")
            nuevo_est = {
                **estado_prev_tarj,
                "opciones_menu_ids": ids_opciones_menu(cands),
            }
            nuevo_est.pop("candidatas_tarjetas_ids", None)
            conv_activa.slot_filling_estado = nuevo_est
            db.commit()
            whatsapp_service.enviar_whatsapp(from_number, menu)
            return True
        else:
            lista_mostrar = tarjetas_en_menu or tarjetas_activas
            menu = _generar_menu_tarjetas(
                lista_mostrar, encabezado="No encontré esa tarjeta. Elegí una:"
            )
            nuevo_est = {
                **estado_prev_tarj,
                "opciones_menu_ids": ids_opciones_menu(lista_mostrar),
            }
            nuevo_est.pop("candidatas_tarjetas_ids", None)
            conv_activa.slot_filling_estado = nuevo_est
            db.commit()
            whatsapp_service.enviar_whatsapp(from_number, menu)
            return True
    if es_sel and tarjeta_elegida and estado_prev_tarj.get("tipo_flujo") == lote_tarjeta_wpp.TIPO_FLUJO:
        return lote_tarjeta_wpp.continuar(
            str(tarjeta_elegida.id), mensaje_texto, usuario, db, from_number, wamid, conv_activa
        )
    if es_sel and tarjeta_elegida:
        estado_prev_tarj.pop("opciones_menu_ids", None)
        estado_prev_tarj.pop("candidatas_tarjetas_ids", None)
        cant_cuotas = int(estado_prev_tarj.get("cantidad_cuotas") or 1)
        monto_total = Decimal(str(estado_prev_tarj.get('monto_total', estado_prev_tarj['monto'])))
        monto_cuota = Decimal(str(estado_prev_tarj.get('monto_cuota', monto_total / Decimal(str(cant_cuotas)))))
        fecha_obj, _ = _resolver_y_validar_fecha(estado_prev_tarj.get('fecha'))
        _, primer_v = calendario_tarjeta_service.resumen_de_compra(tarjeta_elegida, fecha_obj, proximo_resumen=False)
        estado_prev_tarj['tarjeta_id'] = str(tarjeta_elegida.id)
        estado_prev_tarj['tarjeta_nombre'] = tarjeta_elegida.nombre
        estado_prev_tarj['tarjeta_billetera_id'] = str(tarjeta_elegida.billetera_id)
        estado_prev_tarj['cantidad_cuotas'] = cant_cuotas
        estado_prev_tarj['monto_cuota'] = float(monto_cuota)
        estado_prev_tarj['monto_total'] = float(monto_total)
        estado_prev_tarj['monto'] = float(monto_total)
        if 'datos_faltantes' in estado_prev_tarj:
            estado_prev_tarj['datos_faltantes'] = [d for d in estado_prev_tarj['datos_faltantes'] if 'tarjeta' not in d]
        conv_activa.slot_filling_activo = False
        db.flush()
        propuesta_msg = _construir_propuesta_credito(
            estado_prev_tarj,
            tarjeta_elegida,
            cant_cuotas,
            monto_cuota,
            monto_total,
            primer_v,
            se_asumio_tarjeta=False,
            db=db,
            usuario_id=usuario.id,
        )
        nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=propuesta_msg, intent_detectado='registrar_transaccion', entidades=estado_prev_tarj, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
        db.add(nueva_conv)
        db.commit()
        whatsapp_service.enviar_whatsapp(from_number, propuesta_msg)
        return True
    return False


def manejar_aclaracion_cuotas(mensaje_texto: str, usuario: Usuario, db: Session, from_number: str, wamid: str | None=None, conv_activa: ConversacionWpp | None=None) -> bool:
    """Maneja la aclaración de si el monto de una compra en cuotas es el total o por cuota.
Si no aplica, retorna False. Si aplica, persiste ConversacionWpp, envía la respuesta y retorna True."""
    if not (conv_activa and conv_activa.slot_filling_estado and any(('aclarar_cuotas' in d for d in conv_activa.slot_filling_estado.get('datos_faltantes', [])))):
        return False
    from app.routers.whatsapp.propuestas import _construir_propuesta_credito
    estado_prev_cuotas = dict(conv_activa.slot_filling_estado)
    m_txt_norm = normalizar_texto(mensaje_texto)
    es_total = any((w in m_txt_norm for w in ['total', 'el total', 'en total', 'es el total', 'los dos', 'todo']))
    es_por_cuota = any((w in m_txt_norm for w in ['cuota', 'cada cuota', 'por cuota', 'cada una', 'de cada cuota', 'por mes', 'cada mes']))
    if not es_total and (not es_por_cuota):
        whatsapp_service.enviar_whatsapp(from_number, "Decime si es el total o cada cuota.")
        return True
    monto_base = Decimal(str(estado_prev_cuotas['monto']))
    cant_cuotas = int(estado_prev_cuotas.get("cantidad_cuotas") or 1)
    if es_total:
        monto_total = monto_base
        monto_cuota = round(monto_total / Decimal(str(cant_cuotas)), 2)
    else:
        monto_cuota = monto_base
        monto_total = Decimal(str(cant_cuotas)) * monto_cuota
    estado_prev_cuotas['cantidad_cuotas'] = cant_cuotas
    estado_prev_cuotas['monto_cuota'] = float(monto_cuota)
    estado_prev_cuotas['monto_total'] = float(monto_total)
    estado_prev_cuotas['monto'] = float(monto_total)
    if 'datos_faltantes' in estado_prev_cuotas:
        estado_prev_cuotas['datos_faltantes'] = [d for d in estado_prev_cuotas['datos_faltantes'] if 'aclarar_cuotas' not in d]
    tarjetas_activas = _obtener_tarjetas_activas(usuario.id, db)
    posibles_ids = estado_prev_cuotas.pop("tarjetas_posibles_ids", None) or []
    posibles = [t for t in tarjetas_activas if str(t.id) in posibles_ids]
    if len(posibles) > 1:  # nombró una tarjeta que puede ser más de una: se pregunta cuál
        menu = _generar_menu_tarjetas(posibles)
        estado_prev_cuotas["datos_faltantes"] = ["tarjeta"]
        estado_prev_cuotas["opciones_menu_ids"] = ids_opciones_menu(posibles)
        conv_activa.slot_filling_activo = False
        db.add(ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=menu, intent_detectado='slot_filling', entidades=estado_prev_cuotas, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=True, slot_filling_estado=estado_prev_cuotas))
        db.commit()
        whatsapp_service.enviar_whatsapp(from_number, menu)
        return True
    t_id_prev = estado_prev_cuotas.get('tarjeta_id')
    tarjeta_obj = db.get(TarjetaCredito, UUID(t_id_prev)) if t_id_prev else None
    if not tarjeta_obj:
        if len(tarjetas_activas) == 1:
            tarjeta_obj = tarjetas_activas[0]
        elif len(tarjetas_activas) > 1:
            tarjeta_obj = next((t for t in tarjetas_activas if t.billetera and t.billetera.es_principal), tarjetas_activas[0])
    if tarjeta_obj:
        fecha_obj, _ = _resolver_y_validar_fecha(estado_prev_cuotas.get('fecha'))
        _, primer_v = calendario_tarjeta_service.resumen_de_compra(tarjeta_obj, fecha_obj, proximo_resumen=False)
        estado_prev_cuotas['tarjeta_id'] = str(tarjeta_obj.id)
        estado_prev_cuotas['tarjeta_nombre'] = tarjeta_obj.nombre
        estado_prev_cuotas['tarjeta_billetera_id'] = str(tarjeta_obj.billetera_id)
        conv_activa.slot_filling_activo = False
        db.flush()
        propuesta_msg = _construir_propuesta_credito(
            estado_prev_cuotas,
            tarjeta_obj,
            cant_cuotas,
            monto_cuota,
            monto_total,
            primer_v,
            se_asumio_tarjeta=False,
            db=db,
            usuario_id=usuario.id,
        )
        nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=propuesta_msg, intent_detectado='registrar_transaccion', entidades=estado_prev_cuotas, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
        db.add(nueva_conv)
        db.commit()
        whatsapp_service.enviar_whatsapp(from_number, propuesta_msg)
        return True
    return False


def manejar_menu_billetera(mensaje_texto: str, usuario: Usuario, db: Session, from_number: str, wamid: str | None=None, conv_activa: ConversacionWpp | None=None, estado_previo: dict | None=None) -> bool:
    """Maneja la selección de billetera en slot filling (movimientos simples y lotes).
Si no aplica o el mensaje no corresponde a una billetera, retorna False.
Si aplica y procesa la selección o error de rango/moneda, persiste y retorna True."""
    if not (_es_pregunta_billetera(conv_activa) and conv_activa.intent_detectado != 'transferir_fondos' and (not (estado_previo and (estado_previo.get('intent_origen') == 'transferir_fondos' or estado_previo.get('tipo_operacion') in ('transferencia', 'extraccion', 'compra_usd', 'venta_usd'))))):
        return False
    from app.routers.whatsapp.propuestas import _construir_propuesta_transaccion
    estado_previo_bill = dict(conv_activa.slot_filling_estado) if conv_activa.slot_filling_estado else {}
    tipo_mov = estado_previo_bill.get('tipo', 'egreso')
    moneda_str = estado_previo_bill.get('moneda', 'ARS')
    moneda_sel = Moneda.USD if moneda_str == 'USD' else Moneda.ARS
    billeteras_activas = _obtener_billeteras_activas(usuario.id, db, moneda=moneda_sel)
    billeteras_por_id = {str(b.id): b for b in billeteras_activas}
    opciones_ids = estado_previo_bill.get("opciones_menu_ids")
    if opciones_ids:
        lista_ids = [str(cid) for cid in opciones_ids]
        billeteras_en_menu = [
            billeteras_por_id[cid] for cid in lista_ids if cid in billeteras_por_id
        ]
    else:
        billeteras_en_menu = _opciones_mostradas(billeteras_activas)
        lista_ids = [str(b.id) for b in billeteras_en_menu]
    mensaje_limpio = mensaje_texto.strip()
    billetera_elegida = None
    es_seleccion = False
    if mensaje_limpio.isdigit():
        numero = int(mensaje_limpio)
        n_opciones = len(lista_ids)
        if 1 <= numero <= n_opciones:
            bid = lista_ids[numero - 1]
            billetera_elegida = billeteras_por_id.get(bid)
            if billetera_elegida is None:
                menu = _generar_menu_billeteras(
                    billeteras_activas,
                    tipo=tipo_mov,
                    encabezado="No encontré esa cuenta. Elegí una:",
                )
                conv_activa.slot_filling_estado = {
                    **estado_previo_bill,
                    "opciones_menu_ids": ids_opciones_menu(billeteras_activas),
                }
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, menu)
                return True
            es_seleccion = True
        else:
            whatsapp_service.enviar_whatsapp(
                from_number,
                f"Ese número no está en la lista. Elegí del 1 al {n_opciones}.",
            )
            return True
    else:
        b_match, cands = (
            resolver_billetera_cascada(mensaje_limpio, billeteras_en_menu)
            if opciones_ids
            else (None, [])
        )
        if not b_match and not cands:
            b_match, cands = resolver_billetera_cascada(
                mensaje_limpio, billeteras_activas
            )
        if b_match:
            billetera_elegida = b_match
            es_seleccion = True
        elif len(cands) > 1:
            menu_acotado = _generar_menu_billeteras(cands, tipo=tipo_mov)
            conv_activa.slot_filling_estado = {
                **estado_previo_bill,
                "opciones_menu_ids": ids_opciones_menu(cands),
            }
            db.commit()
            whatsapp_service.enviar_whatsapp(from_number, menu_acotado)
            return True
        else:
            todas = _obtener_billeteras_activas(usuario.id, db)
            b_otra, _ = resolver_billetera_cascada(mensaje_limpio, todas)
            if b_otra and b_otra.moneda != moneda_sel:
                nom_otra = 'dólares' if b_otra.moneda == Moneda.USD else 'pesos'
                nom_mov = 'pesos' if moneda_sel == Moneda.ARS else 'dólares'
                sust_m = 'el ingreso' if tipo_mov == 'ingreso' else 'el gasto'
                enc_m = (
                    f'{nombre_wpp(b_otra)} es en {nom_otra} y {sust_m} '
                    f'es en {nom_mov}. Elegí otra:'
                )
                menu = _generar_menu_billeteras(billeteras_activas, tipo=tipo_mov, encabezado=enc_m)
                conv_activa.slot_filling_estado = {
                    **estado_previo_bill,
                    "opciones_menu_ids": ids_opciones_menu(billeteras_activas),
                }
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, menu)
                return True
    if es_seleccion and billetera_elegida:
        estado_previo_bill.pop("opciones_menu_ids", None)
        orig_txt = estado_previo_bill.get("mensaje_original") or (
            conv_activa.transcripcion
            if conv_activa.tipo_mensaje == TipoMensajeWpp.AUDIO
            and conv_activa.transcripcion
            else conv_activa.mensaje_usuario
        )
        if orig_txt:
            estado_previo_bill["mensaje_original"] = orig_txt
        if estado_previo_bill.get('tipo_flujo') == 'lote_slot_filling':
            for op_idx in estado_previo_bill.get('ops_pendientes_ids', []):
                for op in estado_previo_bill.get('operaciones', []):
                    if op.get('id') == op_idx:
                        op['billetera'] = nombre_wpp(billetera_elegida)
                        op['billetera_id'] = str(billetera_elegida.id)
                        op['resuelta'] = True
            ops_restantes = [op for op in estado_previo_bill.get('operaciones', []) if not op.get('resuelta')]
            if ops_restantes:
                mon_r = ops_restantes[0].get('moneda', 'ARS')
                tipo_r = ops_restantes[0].get('tipo', 'egreso')
                todas_igual = all((op.get('moneda', 'ARS') == mon_r and op.get('tipo', 'egreso') == tipo_r for op in ops_restantes))
                bills_mon = _obtener_billeteras_activas(usuario.id, db, moneda=Moneda.USD if mon_r == 'USD' else Moneda.ARS)
                if todas_igual:
                    enc = (
                        '¿A qué cuenta entraron los ingresos?'
                        if tipo_r == 'ingreso'
                        else '¿De qué cuenta salieron los gastos?'
                    )
                    pregunta_sgte = _generar_menu_billeteras(bills_mon, tipo=tipo_r, encabezado=enc)
                    nuevas_pend = [op['id'] for op in ops_restantes]
                else:
                    op_sgte = ops_restantes[0]
                    mon_sgte = Moneda.USD if mon_r == 'USD' else Moneda.ARS
                    m_fmt = formatear_monto(float(op_sgte['monto']), mon_sgte, con_decimales=False)
                    c_disp = _nombre_corto_categoria(op_sgte.get('categoria'))
                    if tipo_r == 'ingreso':
                        enc = f'¿A qué cuenta entraron los {m_fmt} de {c_disp}?'
                    else:
                        enc = f'¿De qué cuenta salieron los {m_fmt} de {c_disp}?'
                    pregunta_sgte = _generar_menu_billeteras(bills_mon, tipo=tipo_r, encabezado=enc)
                    nuevas_pend = [op_sgte['id']]
                estado_previo_bill['ops_pendientes_ids'] = nuevas_pend
                estado_previo_bill['moneda'] = mon_r
                estado_previo_bill['tipo'] = tipo_r
                estado_previo_bill["opciones_menu_ids"] = ids_opciones_menu(bills_mon)
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=pregunta_sgte, intent_detectado='slot_filling', entidades=estado_previo_bill, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=True, slot_filling_estado=estado_previo_bill)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, pregunta_sgte)
                return True
            ops_todas = estado_previo_bill.get('operaciones', [])
            entidades_lote = dict(ops_todas[0])
            if estado_previo_bill.get("mensaje_original"):
                entidades_lote["mensaje_original"] = estado_previo_bill[
                    "mensaje_original"
                ]
            if estado_previo_bill.get("origen_imagen") or estado_previo_bill.get("es_imagen"):
                entidades_lote["origen_imagen"] = True
            if estado_previo_bill.get("confianza_baja"):
                entidades_lote["confianza_baja"] = True
            entidades_lote['transacciones_adicionales'] = [dict(o) for o in ops_todas[1:]]
            hay_lote_dup, m_dup, mon_dup, cat_dup = _detectar_duplicados_en_lote(entidades_lote)
            if hay_lote_dup:
                mon_lote_dup = Moneda.USD if mon_dup == 'USD' else Moneda.ARS
                m_dup_fmt = formatear_monto(float(m_dup), mon_lote_dup, con_decimales=False)
                pregunta_lote = f'Mandaste 2 veces {m_dup_fmt} en {cat_dup}. ¿Anoto los dos?'
                intent_val = 'verificar_lote_duplicado'
                slot_activo_val = True
                slot_estado_val = {**entidades_lote, 'tipo_flujo': 'verificacion_lote_duplicado', 'billetera_resuelta_nombre': billetera_elegida.nombre, 'datos_faltantes': ['confirmar_lote']}
                slot_estado_val['billetera_resuelta_nombre'] = nombre_wpp(billetera_elegida)
                propuesta_msg = pregunta_lote
            else:
                propuesta_msg = _construir_propuesta_transaccion(
                    entidades_lote,
                    billetera_nombre=nombre_wpp(billetera_elegida),
                    se_asumio_principal=False,
                    billeteras_usuario=_obtener_billeteras_activas(usuario.id, db),
                    db=db,
                    usuario_id=usuario.id,
                )
                intent_val = 'registrar_transaccion'
                slot_activo_val = False
                slot_estado_val = None
            nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=propuesta_msg, intent_detectado=intent_val, entidades=entidades_lote, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=slot_activo_val, slot_filling_estado=slot_estado_val)
            db.add(nueva_conv)
            db.flush()
            from app.routers.whatsapp.registro import _registrar_directo_si_corresponde
            es_img = bool(entidades_lote.get("origen_imagen") or entidades_lote.get("es_imagen") or estado_previo_bill.get("origen_imagen") or estado_previo_bill.get("es_imagen"))
            reg_dir, resp_dir = _registrar_directo_si_corresponde(
                usuario, db, nueva_conv, es_credito=False, es_imagen=es_img, es_duplicado=(intent_val != "registrar_transaccion"), se_asumio_principal=False
            )
            if not reg_dir and nueva_conv.accion_ejecutada != "error":
                db.commit()
            whatsapp_service.enviar_whatsapp(from_number, resp_dir)
            return True
        clave_bill = 'billetera_destino' if tipo_mov == 'ingreso' else 'billetera_origen'
        clave_otra = 'billetera_origen' if tipo_mov == 'ingreso' else 'billetera_destino'
        estado_previo_bill[clave_bill] = nombre_wpp(billetera_elegida)
        estado_previo_bill.pop(clave_otra, None)
        if 'datos_faltantes' in estado_previo_bill:
            estado_previo_bill['datos_faltantes'] = [d for d in estado_previo_bill['datos_faltantes'] if d not in ('billetera_origen', 'billetera_destino', 'billetera')]
        conv_activa.slot_filling_activo = False
        db.flush()
        sub_cobrada, tx_cobrada = (None, None)
        if tipo_mov == 'egreso':
            sub_cobrada, tx_cobrada = _buscar_suscripcion_cobrada_periodo_actual(usuario.id, Decimal(str(estado_previo_bill['monto'])), estado_previo_bill.get('servicio') or estado_previo_bill.get('descripcion') or estado_previo_bill.get('concepto') or mensaje_texto, db)
        if sub_cobrada and tx_cobrada:
            m_fmt = formatear_monto(float(tx_cobrada.monto), tx_cobrada.moneda, con_decimales=False)
            propuesta_msg = (
                f'{sub_cobrada.nombre} ({m_fmt}) ya se cobró solo este mes. ¿Lo anoto igual?'
            )
            intent_val = 'verificar_duplicado_suscripcion'
            slot_activo_val = True
            slot_estado_val = {**estado_previo_bill, 'tipo_flujo': 'verificacion_duplicado_suscripcion', 'suscripcion_id': str(sub_cobrada.id), 'servicio_nombre': sub_cobrada.nombre, 'billetera_resuelta_nombre': billetera_elegida.nombre, 'datos_faltantes': ['confirmar_gasto_aparte']}
            slot_estado_val['billetera_resuelta_nombre'] = nombre_wpp(billetera_elegida)
        else:
            cat_id_chk, _ = _resolver_categoria_y_subcategoria(estado_previo_bill.get('categoria'), usuario.id, db, tipo=tipo_mov)
            tx_dup = _buscar_transaccion_duplicada_reciente(
                usuario.id,
                Decimal(str(estado_previo_bill['monto'])),
                moneda_sel,
                cat_id_chk,
                db,
                fecha=_resolver_fecha_transaccion(estado_previo_bill.get('fecha')),
                tipo=tipo_mov,
            )
            if tx_dup:
                hora_dup = tx_dup.fecha_creacion.astimezone(TZ_ARGENTINA).strftime('%H:%M')
                cat_disp = _nombre_corto_categoria(estado_previo_bill.get('categoria'))
                m_dup_val = float(estado_previo_bill['monto'])
                m_fmt = formatear_monto(m_dup_val, moneda_sel, con_decimales=False)
                propuesta_msg = (
                    f'A las {hora_dup} ya anotaste {m_fmt} en {cat_disp}. ¿Lo anoto otra vez?'
                )
                intent_val = 'verificar_duplicado'
                slot_activo_val = True
                slot_estado_val = {**estado_previo_bill, 'tipo_flujo': 'verificacion_duplicado', 'billetera_resuelta_nombre': billetera_elegida.nombre, 'hora_anterior': hora_dup, 'datos_faltantes': ['confirmar_duplicado']}
                slot_estado_val['billetera_resuelta_nombre'] = nombre_wpp(billetera_elegida)
            else:
                propuesta_msg = _construir_propuesta_transaccion(
                    estado_previo_bill,
                    nombre_wpp(billetera_elegida),
                    se_asumio_principal=False,
                    billetera_moneda=billetera_elegida.moneda,
                    db=db,
                    usuario_id=usuario.id,
                )
                intent_val = 'registrar_transaccion'
                slot_activo_val = False
                slot_estado_val = None
        nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=propuesta_msg, intent_detectado=intent_val, entidades=estado_previo_bill, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=slot_activo_val, slot_filling_estado=slot_estado_val)
        db.add(nueva_conv)
        db.flush()
        from app.routers.whatsapp.registro import _registrar_directo_si_corresponde
        es_img = bool(estado_previo_bill.get("origen_imagen") or estado_previo_bill.get("es_imagen"))
        reg_dir, resp_dir = _registrar_directo_si_corresponde(
            usuario, db, nueva_conv, es_credito=False, es_imagen=es_img, es_duplicado=(intent_val != "registrar_transaccion"), se_asumio_principal=False
        )
        if not reg_dir and nueva_conv.accion_ejecutada != "error":
            db.commit()
        whatsapp_service.enviar_whatsapp(from_number, resp_dir)
        return True
    return False


def manejar_verificaciones_slot_filling(
    mensaje_texto: str,
    usuario: Usuario,
    db: Session,
    from_number: str,
    wamid: str | None = None,
) -> bool:
    """Maneja las respuestas a verificaciones de slot filling pendientes:
    duplicados simples, lotes duplicados, duplicados de suscripción, ambigüedad y alta de suscripción.
    Si procesa o cancela el flujo, persiste y retorna True.
    Si no aplica o el usuario ignora la pregunta con otro mensaje, retorna False.
    """
    from app.routers.whatsapp.registro import _registrar_movimiento_directo

    conv_activa_dup = _buscar_slot_filling_activo(usuario.id, db)
    if conv_activa_dup and conv_activa_dup.slot_filling_estado:
        tipo_flujo = conv_activa_dup.slot_filling_estado.get('tipo_flujo')
        if tipo_flujo == 'verificacion_duplicado':
            if _es_confirmacion_nuevo_movimiento(mensaje_texto):
                entidades_pend = conv_activa_dup.slot_filling_estado
                tx_creada, msg_confirm = _registrar_movimiento_directo(usuario, entidades_pend, db)
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = str(tx_creada.id) if tx_creada else 'error'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_confirm, intent_detectado='confirmar_duplicado', entidades=entidades_pend, accion_ejecutada=str(tx_creada.id) if tx_creada else None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_confirm)
                return True
            elif _es_descarte_duplicado(mensaje_texto):
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = 'descartado_por_duplicado'
                msg_desc = 'Listo, no lo anoto.'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_desc, intent_detectado='cancelar', entidades={}, accion_ejecutada='descartado_por_duplicado', confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_desc)
                return True
        elif tipo_flujo == 'verificacion_lote_duplicado':
            if _es_confirmacion_lote_ambos(mensaje_texto):
                entidades_pend = conv_activa_dup.slot_filling_estado
                tx_creada, msg_confirm = _registrar_movimiento_directo(usuario, entidades_pend, db, registrar_adicionales=True)
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = str(tx_creada.id) if tx_creada else 'error'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_confirm, intent_detectado='confirmar_lote', entidades=entidades_pend, accion_ejecutada=str(tx_creada.id) if tx_creada else None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_confirm)
                return True
            elif _es_confirmacion_lote_uno_solo(mensaje_texto):
                entidades_pend = dict(conv_activa_dup.slot_filling_estado)
                entidades_pend['transacciones_adicionales'] = []
                tx_creada, msg_confirm = _registrar_movimiento_directo(usuario, entidades_pend, db, registrar_adicionales=False)
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = str(tx_creada.id) if tx_creada else 'error'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_confirm, intent_detectado='confirmar_lote_uno', entidades=entidades_pend, accion_ejecutada=str(tx_creada.id) if tx_creada else None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_confirm)
                return True
            elif _es_descarte_duplicado(mensaje_texto):
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = 'descartado_por_duplicado'
                msg_desc = 'Listo, no lo anoto.'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_desc, intent_detectado='cancelar', entidades={}, accion_ejecutada='descartado_por_duplicado', confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_desc)
                return True
        elif tipo_flujo == 'verificacion_duplicado_suscripcion':
            if _es_confirmacion_gasto_aparte(mensaje_texto):
                entidades_pend = conv_activa_dup.slot_filling_estado
                tx_creada, msg_confirm = _registrar_movimiento_directo(usuario, entidades_pend, db)
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = str(tx_creada.id) if tx_creada else 'error'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_confirm, intent_detectado='confirmar_gasto_aparte', entidades=entidades_pend, accion_ejecutada=str(tx_creada.id) if tx_creada else None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_confirm)
                return True
            elif _es_cancelacion(mensaje_texto) or _es_descarte_duplicado(mensaje_texto):
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = 'descartado_por_duplicado'
                msg_desc = 'Listo, no lo anoto.'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_desc, intent_detectado='cancelar', entidades={}, accion_ejecutada='cancelada', confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_desc)
                return True
        elif tipo_flujo == 'ambiguedad_suscripcion':
            norm_amb = normalizar_texto(mensaje_texto)
            if norm_amb in (
                'cancelar', 'cancela', 'cancelalo', 'deja', 'dejá',
                'dejalo', 'olvidate', 'olvidalo', 'no importa',
                'no quiero', 'no hace falta',
            ):
                return False
            srv_nom = conv_activa_dup.slot_filling_estado.get('servicio')
            monto_guard = conv_activa_dup.slot_filling_estado.get('monto')
            moneda_guard = conv_activa_dup.slot_filling_estado.get('moneda', 'ARS')
            msg_orig_amb = conv_activa_dup.slot_filling_estado.get('mensaje_original')
            es_si_sub = _es_confirmacion(mensaje_texto) or any(
                w in norm_amb
                for w in [
                    'suscripcion', 'suscripción', 'me suscribi', 'me suscribí',
                    'es una suscripcion', 'es suscripcion', 'abono', 'todos los meses',
                ]
            )
            es_no_gasto = _es_cancelacion(mensaje_texto) or any(
                w in norm_amb
                for w in [
                    'gasto', 'unico', 'único', 'gasto unico',
                    'es un gasto', 'una vez', 'de una vez',
                ]
            )
            if es_si_sub:
                srv_cat = buscar_servicio_por_texto(srv_nom) if srv_nom else None
                if monto_guard is not None:
                    billetera_obj = cuenta_para_suscripcion(db, usuario.id)
                    proximo_cobro = suscripcion_service.calcular_siguiente_cobro(
                        hoy_argentina(), 'mensual'
                    )
                    fecha_fmt = proximo_cobro.strftime('%d/%m')
                    mon_enum = Moneda.USD if moneda_guard == 'USD' else Moneda.ARS
                    monto_fmt = formatear_monto(
                        float(monto_guard), mon_enum, con_decimales=False
                    )
                    medio_pago_txt = f'desde {nombre_wpp(billetera_obj)}' if billetera_obj else ''
                    desde_suf = f' {medio_pago_txt}' if medio_pago_txt else ''
                    propuesta_msg = (
                        f'{srv_nom}: {monto_fmt} por mes{desde_suf}, '
                        f'primer cobro el {fecha_fmt}.\n'
                        '¿Anoto la suscripción?'
                    )
                    conv_activa_dup.slot_filling_activo = False
                    conv_activa_dup.accion_ejecutada = 'propuesta_creada'
                    db.flush()
                    cat_sugerida = (
                        srv_cat.get('categoria_sugerida')
                        if srv_cat
                        else 'Entretenimiento'
                    )
                    nueva_conv = ConversacionWpp(
                        usuario_id=usuario.id,
                        wamid=wamid,
                        mensaje_usuario=mensaje_texto,
                        tipo_mensaje=TipoMensajeWpp.TEXTO,
                        transcripcion=None,
                        mensaje_bot=propuesta_msg,
                        intent_detectado='agregar_suscripcion',
                        entidades={
                            'servicio': srv_nom,
                            'monto': float(monto_guard),
                            'moneda': moneda_guard,
                            'frecuencia': 'mensual',
                            'billetera_id': str(billetera_obj.id) if billetera_obj else None,
                            'medio_pago_txt': medio_pago_txt,
                            'proximo_cobro': proximo_cobro.isoformat(),
                            'categoria': cat_sugerida,
                        },
                        accion_ejecutada=None,
                        confianza=Decimal('1.000'),
                        slot_filling_activo=False,
                        slot_filling_estado=None,
                    )
                    db.add(nueva_conv)
                    db.commit()
                    whatsapp_service.enviar_whatsapp(from_number, propuesta_msg)
                    return True

                msg_frec = (
                    f'¿Cada cuánto se paga {srv_nom}? Mensual, bimestral, '
                    'trimestral, semestral o anual.'
                )
                if srv_cat and srv_cat.get('frecuencia_sugerida'):
                    frec_tipica = srv_cat['frecuencia_sugerida']
                    msg_frec = f'Lo habitual es {frec_tipica}.\n{msg_frec}'
                conv_activa_dup.slot_filling_estado = {
                    'tipo_flujo': 'crear_suscripcion_frecuencia',
                    'servicio': srv_nom,
                    'monto': monto_guard,
                    'moneda': moneda_guard,
                }
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_frec)
                return True
            elif es_no_gasto:
                if monto_guard is not None:
                    from app.routers.whatsapp.registro import _registrar_movimiento_directo

                    cat_catalogo = _categoria_servicio_catalogo(srv_nom)
                    srv_cat = buscar_servicio_por_texto(srv_nom) if srv_nom else None
                    cat_gasto = cat_catalogo or (
                        srv_cat.get("categoria_sugerida")
                        if srv_cat and srv_cat.get("categoria_sugerida")
                        else "Otros"
                    )
                    ent_gasto = {
                        'tipo': 'egreso',
                        'monto': float(monto_guard),
                        'moneda': moneda_guard,
                        'categoria': cat_gasto,
                        'descripcion': srv_nom,
                    }
                    conv_activa_dup.slot_filling_activo = False
                    conv_activa_dup.accion_ejecutada = 'gasto_suelto'
                    tx_gasto, msg_gasto = _registrar_movimiento_directo(
                        usuario,
                        ent_gasto,
                        db,
                        registrar_adicionales=False,
                        mensaje_original=msg_orig_amb,
                    )
                    nueva_conv = ConversacionWpp(
                        usuario_id=usuario.id,
                        wamid=wamid,
                        mensaje_usuario=mensaje_texto,
                        tipo_mensaje=TipoMensajeWpp.TEXTO,
                        transcripcion=None,
                        mensaje_bot=msg_gasto,
                        intent_detectado='registrar_transaccion',
                        entidades=ent_gasto,
                        accion_ejecutada=str(tx_gasto.id) if tx_gasto else None,
                        confianza=Decimal('1.000'),
                        slot_filling_activo=False,
                        slot_filling_estado=None,
                    )
                    db.add(nueva_conv)
                    db.commit()
                    whatsapp_service.enviar_whatsapp(from_number, msg_gasto)
                    return True

                msg_monto = f'¿Cuánto gastaste en {srv_nom}?'
                conv_activa_dup.slot_filling_estado = {
                    'tipo_flujo': 'pedir_monto_gasto',
                    'concepto': srv_nom,
                    'categoria': 'Entretenimiento',
                }
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_monto)
                return True
        elif tipo_flujo == 'crear_suscripcion_frecuencia':
            frec = _extraer_frecuencia_mencionada(mensaje_texto)
            if frec:
                srv_nom = conv_activa_dup.slot_filling_estado.get('servicio')
                monto_val = conv_activa_dup.slot_filling_estado.get('monto')
                moneda_val = conv_activa_dup.slot_filling_estado.get('moneda', 'ARS')
                if monto_val is not None:
                    billetera_obj = cuenta_para_suscripcion(db, usuario.id)
                    proximo_cobro = suscripcion_service.calcular_siguiente_cobro(hoy_argentina(), frec)
                    fecha_fmt = proximo_cobro.strftime('%d/%m')
                    mon_enum = Moneda.USD if moneda_val == 'USD' else Moneda.ARS
                    monto_fmt = formatear_monto(float(monto_val), mon_enum, con_decimales=False)
                    frec_txt = {
                        'mensual': 'por mes', 'bimestral': 'cada 2 meses',
                        'trimestral': 'cada 3 meses', 'semestral': 'cada 6 meses',
                        'anual': 'por año',
                    }.get(frec, frec)
                    medio_pago_txt = f'desde {nombre_wpp(billetera_obj)}' if billetera_obj else ''
                    desde_suf = f' {medio_pago_txt}' if medio_pago_txt else ''
                    propuesta_msg = (
                        f'{srv_nom}: {monto_fmt} {frec_txt}{desde_suf}, '
                        f'primer cobro el {fecha_fmt}.\n'
                        '¿Anoto la suscripción?'
                    )
                    conv_activa_dup.slot_filling_activo = False
                    conv_activa_dup.accion_ejecutada = 'propuesta_creada'
                    db.flush()
                    srv_cat = buscar_servicio_por_texto(srv_nom) if srv_nom else None
                    cat_sugerida = srv_cat.get('categoria_sugerida') if srv_cat else 'Entretenimiento'
                    nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=propuesta_msg, intent_detectado='agregar_suscripcion', entidades={'servicio': srv_nom, 'monto': float(monto_val), 'moneda': moneda_val, 'frecuencia': frec, 'billetera_id': str(billetera_obj.id) if billetera_obj else None, 'medio_pago_txt': medio_pago_txt, 'proximo_cobro': proximo_cobro.isoformat(), 'categoria': cat_sugerida}, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                    db.add(nueva_conv)
                    db.commit()
                    whatsapp_service.enviar_whatsapp(from_number, propuesta_msg)
                    return True
                else:
                    msg_monto = f'¿Cuánto pagás por {srv_nom}?'
                    conv_activa_dup.slot_filling_estado['frecuencia'] = frec
                    conv_activa_dup.slot_filling_estado['tipo_flujo'] = 'crear_suscripcion_monto'
                    db.commit()
                    whatsapp_service.enviar_whatsapp(from_number, msg_monto)
                    return True
            else:
                if _es_cancelacion(mensaje_texto):
                    return False
                whatsapp_service.enviar_whatsapp(
                    from_number,
                    'Decime una: mensual, bimestral, trimestral, semestral o anual.',
                )
                return True
        elif tipo_flujo == 'duplicado_suscripcion_existente':
            norm_dup = normalizar_texto(mensaje_texto)
            es_sumar_otra = _es_confirmacion(mensaje_texto) or any(
                w in norm_dup
                for w in ['otra', 'otra igual', 'crear otra', 'si', 'sí', 'registrar otra']
            )
            if es_sumar_otra:
                srv_nom = conv_activa_dup.slot_filling_estado.get('servicio')
                monto_val = conv_activa_dup.slot_filling_estado.get('monto')
                moneda_val = conv_activa_dup.slot_filling_estado.get('moneda', 'ARS')
                frec = conv_activa_dup.slot_filling_estado.get('frecuencia') or 'mensual'
                billetera_obj = cuenta_para_suscripcion(db, usuario.id)
                proximo_cobro = suscripcion_service.calcular_siguiente_cobro(hoy_argentina(), frec)
                fecha_fmt = proximo_cobro.strftime('%d/%m')
                mon_enum = Moneda.USD if moneda_val == 'USD' else Moneda.ARS
                monto_fmt = formatear_monto(float(monto_val), mon_enum, con_decimales=False)
                frec_txt = {
                    'mensual': 'por mes', 'bimestral': 'cada 2 meses',
                    'trimestral': 'cada 3 meses', 'semestral': 'cada 6 meses',
                    'anual': 'por año',
                }.get(frec, frec)
                medio_pago_txt = f'desde {nombre_wpp(billetera_obj)}' if billetera_obj else ''
                desde_suf = f' {medio_pago_txt}' if medio_pago_txt else ''
                propuesta_msg = (
                    f'{srv_nom}: {monto_fmt} {frec_txt}{desde_suf}, primer cobro el {fecha_fmt}.\n'
                    '¿Anoto la suscripción?'
                )
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = 'propuesta_creada'
                db.flush()
                srv_cat = buscar_servicio_por_texto(srv_nom) if srv_nom else None
                cat_sugerida = srv_cat.get('categoria_sugerida') if srv_cat else 'Entretenimiento'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=propuesta_msg, intent_detectado='agregar_suscripcion', entidades={'servicio': srv_nom, 'monto': float(monto_val), 'moneda': moneda_val, 'frecuencia': frec, 'billetera_id': str(billetera_obj.id) if billetera_obj else None, 'medio_pago_txt': medio_pago_txt, 'proximo_cobro': proximo_cobro.isoformat(), 'categoria': cat_sugerida}, accion_ejecutada=None, confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, propuesta_msg)
                return True
            else:
                conv_activa_dup.slot_filling_activo = False
                conv_activa_dup.accion_ejecutada = 'cancelada'
                msg_desc = 'Listo, cancelado.'
                nueva_conv = ConversacionWpp(usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=msg_desc, intent_detectado='cancelar', entidades={}, accion_ejecutada='cancelada', confianza=Decimal('1.000'), slot_filling_activo=False, slot_filling_estado=None)
                db.add(nueva_conv)
                db.commit()
                whatsapp_service.enviar_whatsapp(from_number, msg_desc)
                return True

    return False
