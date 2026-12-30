"""
Compras en cuotas sin tarjeta por WhatsApp (D-CST, VG): «compré zapatillas de 160k con Mercado
Crédito en 4 cuotas de 40k». La compra queda atada a la cuenta de la que salen las cuotas; cada cuota
sale sola de esa cuenta el día que vence (app/services/cuotas_sin_tarjeta_service.py).

Flujo: propuesta con «¿Las anoto?» (nunca registro directo, como con tarjeta). Si no se sabe de qué
cuenta salen, pregunta con lista; si no se sabe si el monto es el total o cada cuota, lo pregunta.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from uuid import UUID

from dateutil.relativedelta import relativedelta
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.transaccion import OrigenTransaccion, TipoTransaccion, Transaccion
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.cuentas_wpp import nombre_contenedor, nombre_wpp
from app.routers.whatsapp.db_lookups import (
    _obtener_billeteras_activas,
    _resolver_categoria_y_subcategoria,
)
from app.routers.whatsapp.parsers import (
    _interpretar_cuotas,
    _nombre_corto_categoria,
    _resolver_y_validar_fecha,
)
from app.routers.whatsapp.precio_contado_lote import _extraer_precio_contado
from app.routers.whatsapp.propuestas import _resolver_cat_display_wpp, fecha_y_aviso_propuesta
from app.routers.whatsapp.resolvers_cascada import (
    _buscar_billetera_en_texto,
    _generar_menu_billeteras,
    ids_opciones_menu,
)
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import ai_service, transaccion_service, whatsapp_service
from app.services.definiciones_service import es_billetera_de_inversion
from app.services.evento_service import emitir_evento_actualizacion
from app.services.plazo_fijo_service import es_plazo_fijo
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

TIPO_FLUJO = "propuesta_cuotas_sin_tarjeta"
PREGUNTA_CUENTA = "¿De qué cuenta salen las cuotas?"
# Frases que dicen que la compra en cuotas no es con tarjeta (ya normalizadas, sin tildes)
FRASES_SIN_TARJETA = ("mercado credito", "mercadocredito", "cuotas sin tarjeta", "sin tarjeta")
# Palabras que nombran una tarjeta: con ellas, sin tarjetas cargadas sigue el aviso de siempre
_RX_TARJETA = re.compile(r"\b(?:tarjeta|tarje|visa|master|mastercard|amex|american|cabal|naranja)\b")
_RX_CUOTAS = re.compile(r"\b\d+\s*(?:cuotas?|pagos)\b")


def menciona_sin_tarjeta(m_norm: str) -> bool:
    """True si el mensaje dice que la compra en cuotas no es con tarjeta."""
    return any(f in m_norm for f in FRASES_SIN_TARJETA)


def corresponde(m_norm: str, tarjetas_usuario: list, tipo: str | None) -> bool:
    """
    True si el gasto va como compra en cuotas sin tarjeta: lo dice el mensaje, o habla de cuotas,
    no nombra ninguna tarjeta y la persona no tiene tarjetas cargadas.
    """
    if (tipo or "egreso") != "egreso":
        return False
    if menciona_sin_tarjeta(m_norm):
        return True
    return bool(_RX_CUOTAS.search(m_norm)) and not tarjetas_usuario and not _RX_TARJETA.search(m_norm)


def _es_de_mercado_pago(b: Billetera) -> bool:
    """True si la cuenta es de Mercado Pago (entidad o nombre)."""
    cont = getattr(b, "contenedor", None)
    if getattr(b, "entidad_id", None) == "mercadopago" or getattr(cont, "entidad_id", None) == "mercadopago":
        return True
    nombre = normalizar_texto(f"{nombre_wpp(b)} {nombre_contenedor(b) or ''}")
    return "mercado pago" in nombre or "mercadopago" in nombre


def cuentas_posibles(db: Session, usuario_id: UUID, moneda: Moneda) -> list[Billetera]:
    """Cuentas activas de esa moneda de las que pueden salir cuotas (sin inversión ni plazo fijo)."""
    return [
        b
        for b in _obtener_billeteras_activas(usuario_id, db, moneda=moneda)
        if not es_billetera_de_inversion(b) and not es_plazo_fijo(b)
    ]


def _una_de_dia_a_dia(cands: list[Billetera]) -> Billetera | None:
    """De varias cuentas de la misma billetera, la de día a día principal de su moneda."""
    if len(cands) == 1:
        return cands[0]
    dia = [b for b in cands if getattr(getattr(b, "tipo_cuenta", None), "value", None) == "dia_a_dia"]
    if len(dia) == 1:
        return dia[0]
    principal = [b for b in dia if getattr(b, "principal_de_moneda", False)]
    return principal[0] if len(principal) == 1 else None


def elegir_cuenta(mensaje: str, m_norm: str, cuentas: list[Billetera]) -> Billetera | None:
    """La cuenta de la que salen las cuotas: la nombrada, Mercado Pago si dice Mercado Crédito, o la única."""
    if not cuentas:
        return None
    nombrada = _buscar_billetera_en_texto(mensaje, cuentas, excluir_efectivo=False)
    if nombrada is not None:
        return nombrada
    if "mercado credito" in m_norm or "mercadocredito" in m_norm:
        de_mp = _una_de_dia_a_dia([b for b in cuentas if _es_de_mercado_pago(b)])
        if de_mp is not None:
            return de_mp
    return cuentas[0] if len(cuentas) == 1 else None


def primer_vencimiento(fecha_compra: date) -> date:
    """La primera cuota vence un mes después de la compra (como Mercado Crédito)."""
    return fecha_compra + relativedelta(months=1)


def texto_propuesta(cat: str, cuenta: str, cant: int, cuota, total, moneda, primer_v: date,
                    f_corta: str = "", aviso_fecha: str = "") -> str:
    """Propuesta (familia D5b de REGLAS_TEXTOS_WHATSAPP.md)."""
    venc = primer_v.strftime("%d/%m")
    if cant > 1:
        f_disp = f", {f_corta}" if f_corta else ""
        return (
            f"{aviso_fecha}{cant} cuotas de {formatear_monto(float(cuota), moneda)} en {cat} desde {cuenta} "
            f"({formatear_monto(float(total), moneda)}{f_disp}).\n"
            f"Sin tarjeta: la primera sale sola el {venc}. ¿Las anoto?"
        )
    total_fmt = formatear_monto(float(total), moneda, con_decimales=False)
    f_disp = f" ({f_corta})" if f_corta else ""
    return (
        f"{aviso_fecha}{total_fmt} en {cat} desde {cuenta}, en un pago{f_disp}.\n"
        f"Sin tarjeta: sale solo el {venc}. ¿Lo anoto?"
    )


def texto_anotado(cat: str, cuenta: str, cant: int, cuota, total, moneda, primer_v: date) -> str:
    """Confirmación (familia D5b de REGLAS_TEXTOS_WHATSAPP.md)."""
    venc = primer_v.strftime("%d/%m")
    if cant > 1:
        return (
            f"Listo, anoté {cant} cuotas de {formatear_monto(float(cuota), moneda)} en {cat} "
            f"desde {cuenta}.\n"
            f"Sin tarjeta: cada cuota sale sola de esa cuenta; la primera, el {venc}."
        )
    total_fmt = formatear_monto(float(total), moneda, con_decimales=False)
    return (
        f"Listo, anoté {total_fmt} en {cat} desde {cuenta}, en un pago.\n"
        f"Sin tarjeta: sale solo de esa cuenta el {venc}."
    )


def _limpiar_tarjeta(ent: dict) -> None:
    """Saca de las entidades todo lo que hable de una tarjeta."""
    for k in ("tarjeta", "tarjeta_id", "tarjeta_nombre", "tarjeta_billetera_id"):
        ent.pop(k, None)


def proponer(ent: dict, cuenta: Billetera, db: Session, usuario_id: UUID) -> str:
    """Completa las entidades con la cuenta elegida y arma la propuesta."""
    fecha_obj, _ = _resolver_y_validar_fecha(ent.get("fecha"))
    primer_v = primer_vencimiento(fecha_obj)
    ent["cuotas_sin_tarjeta"] = True
    ent["tipo_flujo"] = TIPO_FLUJO
    ent["cuenta_cuotas_id"] = str(cuenta.id)
    ent["billetera_origen"] = nombre_wpp(cuenta)
    ent["moneda"] = cuenta.moneda.value
    ent["primer_vencimiento"] = primer_v.isoformat()
    ent["datos_faltantes"] = []
    ent.pop("opciones_menu_ids", None)
    cat = _resolver_cat_display_wpp(ent.get("categoria"), db, usuario_id)
    return texto_propuesta(
        cat, nombre_wpp(cuenta), int(ent["cantidad_cuotas"]), ent["monto_cuota"],
        ent["monto_total"], cuenta.moneda, primer_v, *fecha_y_aviso_propuesta(ent),
    )


def resolver(ctx, entidades: dict) -> None:
    """
    Arma la propuesta de la compra en cuotas sin tarjeta, o la pregunta que falta
    (total o cuota; de qué cuenta salen). Deja el resultado en ctx.resultado_ia.
    """
    res = ctx.resultado_ia
    _limpiar_tarjeta(entidades)
    entidades["cuotas_sin_tarjeta"] = True
    ctx.es_credito = False
    m_norm = normalizar_texto(ctx.mensaje_texto)
    moneda = Moneda.USD if str(entidades.get("moneda") or "").upper() == "USD" else Moneda.ARS
    cuentas = cuentas_posibles(ctx.db, ctx.usuario.id, moneda)
    if not cuentas:
        res.update(intent="desconocido", slot_filling=False, datos_faltantes=[])
        res["respuesta_usuario"] = "No tenés cuentas para pagar las cuotas. Creala en miargentum.com"
        return
    monto = entidades.get("monto")
    monto_d = Decimal(str(monto)) if monto not in (None, "") else None
    if not entidades.get("monto_total"):
        cant, cuota, total, ambiguo, err = _interpretar_cuotas(ctx.mensaje_texto, monto_d)
        if err:
            res.update(intent="error_cuotas", slot_filling=False, datos_faltantes=[], respuesta_usuario=err)
            return
        entidades["cantidad_cuotas"] = int(cant or 1)
        if ambiguo or total is None:
            if monto_d is None:
                res.update(intent="desconocido", slot_filling=False, datos_faltantes=[])
                res["respuesta_usuario"] = "Decime cuánto salió y en cuántas cuotas."
                return
            entidades["monto"] = float(monto_d)
            entidades["mensaje_original"] = ctx.mensaje_texto
            entidades["datos_faltantes"] = ["aclarar_cuotas"]
            res.update(intent="slot_filling", slot_filling=True, datos_faltantes=["aclarar_cuotas"])
            m_fmt = formatear_monto(float(monto_d), moneda, con_decimales=False)
            res["respuesta_usuario"] = f"¿Los {m_fmt} son el total o cada cuota?"
            return
        entidades["monto_cuota"] = float(cuota)
        entidades["monto_total"] = float(total)
        entidades["monto"] = float(total)
    cuenta = elegir_cuenta(ctx.mensaje_texto, m_norm, cuentas)
    if cuenta is None:
        entidades["datos_faltantes"] = ["cuenta_cuotas"]
        entidades["opciones_menu_ids"] = ids_opciones_menu(cuentas)
        res.update(intent="slot_filling", slot_filling=True, datos_faltantes=["cuenta_cuotas"])
        res["respuesta_usuario"] = _generar_menu_billeteras(cuentas, encabezado=PREGUNTA_CUENTA)
        return
    res["respuesta_usuario"] = proponer(entidades, cuenta, ctx.db, ctx.usuario.id)
    res.update(intent="registrar_transaccion", slot_filling=False, datos_faltantes=[])
    res["confianza"] = max(float(res.get("confianza") or 0.0), 0.85)


def _responder(usuario: Usuario, db: Session, numero: str, wamid, mensaje: str, texto: str, ent: dict, slot: bool) -> None:
    """Guarda la vuelta de la conversación y manda el texto."""
    db.add(ConversacionWpp(
        usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje,
        tipo_mensaje=TipoMensajeWpp.TEXTO, transcripcion=None, mensaje_bot=texto,
        intent_detectado="slot_filling" if slot else "registrar_transaccion",
        entidades=ent, accion_ejecutada=None, confianza=Decimal("1.000"),
        slot_filling_activo=slot, slot_filling_estado=ent if slot else None,
    ))
    db.commit()
    whatsapp_service.enviar_whatsapp(numero, texto)


def manejar_respuesta(
    mensaje_texto: str, usuario: Usuario, db: Session, from_number: str,
    wamid: str | None = None, conv_activa: ConversacionWpp | None = None,
) -> bool:
    """
    Contesta las preguntas de una compra en cuotas sin tarjeta: total o cuota y de qué cuenta salen.
    Devuelve False si la conversación activa no es de este flujo.
    """
    estado = dict(conv_activa.slot_filling_estado or {}) if conv_activa else {}
    faltan = estado.get("datos_faltantes") or []
    if not estado.get("cuotas_sin_tarjeta") or not any(d in ("aclarar_cuotas", "cuenta_cuotas") for d in faltan):
        return False
    m_norm = normalizar_texto(mensaje_texto)
    moneda = Moneda.USD if str(estado.get("moneda") or "").upper() == "USD" else Moneda.ARS
    if "aclarar_cuotas" in faltan:
        es_total = any(w in m_norm for w in ("total", "todo"))
        es_cuota = any(w in m_norm for w in ("cuota", "cada una", "por mes", "cada mes"))
        if es_total == es_cuota:
            whatsapp_service.enviar_whatsapp(from_number, "Decime si es el total o cada cuota.")
            return True
        base = Decimal(str(estado["monto"]))
        cant = int(estado.get("cantidad_cuotas") or 1)
        total = base if es_total else base * cant
        estado["monto_cuota"] = float((total / cant).quantize(Decimal("0.01")) if es_total else base)
        estado["monto_total"] = float(total)
        estado["monto"] = float(total)
        estado["datos_faltantes"] = []
        cuentas = cuentas_posibles(db, usuario.id, moneda)
        m_orig = estado.get("mensaje_original") or ""
        cuenta = elegir_cuenta(m_orig, normalizar_texto(m_orig), cuentas) if cuentas else None
        if cuenta is None and len(cuentas) == 1:
            cuenta = cuentas[0]
    else:
        ids = [str(i) for i in (estado.get("opciones_menu_ids") or [])]
        por_id = {str(b.id): b for b in cuentas_posibles(db, usuario.id, moneda)}
        opciones = [por_id[i] for i in ids if i in por_id]
        cuenta = None
        if mensaje_texto.strip().isdigit():
            n = int(mensaje_texto.strip())
            if not 1 <= n <= len(opciones):
                whatsapp_service.enviar_whatsapp(
                    from_number, f"Ese número no está en la lista. Elegí del 1 al {len(opciones)}."
                )
                return True
            cuenta = opciones[n - 1]
        else:
            cuenta = _buscar_billetera_en_texto(mensaje_texto, opciones, excluir_efectivo=False)
        if cuenta is None:
            texto = _generar_menu_billeteras(opciones, encabezado="No encontré esa cuenta. Elegí una:")
            whatsapp_service.enviar_whatsapp(from_number, texto)
            return True
        cuentas = opciones
    conv_activa.slot_filling_activo = False
    if cuenta is None:
        estado["datos_faltantes"] = ["cuenta_cuotas"]
        estado["opciones_menu_ids"] = ids_opciones_menu(cuentas)
        _responder(usuario, db, from_number, wamid, mensaje_texto,
                   _generar_menu_billeteras(cuentas, encabezado=PREGUNTA_CUENTA), estado, True)
        return True
    texto = proponer(estado, cuenta, db, usuario.id)
    _responder(usuario, db, from_number, wamid, mensaje_texto, texto, estado, False)
    return True


def registrar(
    usuario: Usuario, entidades: dict, db: Session,
    conv_previa: ConversacionWpp | None = None, mensaje_original: str | None = None,
) -> tuple[Transaccion | None, str]:
    """Anota la compra en cuotas sin tarjeta confirmada y arma el texto de confirmación."""
    cuenta = db.get(Billetera, UUID(str(entidades["cuenta_cuotas_id"])))
    if cuenta is None or cuenta.usuario_id != usuario.id:
        return None, "No encontré esa cuenta. Mandame el gasto de nuevo con el nombre de la cuenta."
    cant = int(entidades.get("cantidad_cuotas") or 1)
    total = Decimal(str(entidades["monto_total"]))
    cuota = Decimal(str(entidades.get("monto_cuota") or total / cant))
    fecha_obj, _ = _resolver_y_validar_fecha(entidades.get("fecha"))
    primer_v = primer_vencimiento(fecha_obj)
    cat_id, subcat_id = _resolver_categoria_y_subcategoria(entidades.get("categoria"), usuario.id, db, tipo="egreso")
    msg_orig = mensaje_original or (conv_previa.mensaje_usuario if conv_previa else None)
    desc = ai_service.sanitizar_descripcion(entidades.get("descripcion"), mensaje_original=msg_orig, tipo="egreso")
    data_tx = TransaccionCreate(
        tipo=TipoTransaccion.EGRESO,
        monto=total,
        moneda=cuenta.moneda,
        fecha=fecha_obj,
        descripcion=desc or _nombre_corto_categoria(entidades.get("categoria")),
        metodo_pago=transaccion_service.deducir_metodo_pago(cuenta, tarjeta_id=None, tipo="egreso"),
        billetera_id=cuenta.id,
        categoria_id=cat_id,
        subcategoria_id=subcat_id,
        origen=OrigenTransaccion.IA_WPP,
        es_padre_cuotas=True,
        primer_vencimiento_manual=primer_v,
        info_cuotas=InfoCuotas(
            cantidad_cuotas=cant,
            cuota_inicial=1,
            tiene_interes=False,
            tasa_interes=None,
            monto_total=total,
            precio_contado=entidades.get("precio_contado") or _extraer_precio_contado(msg_orig),
            proximo_resumen=False,
        ),
    )
    tx = transaccion_service.crear_transaccion(db=db, usuario_id=usuario.id, data=data_tx, commit=False)
    if conv_previa is not None:
        conv_previa.accion_ejecutada = str(tx.id)
    emitir_evento_actualizacion(db, usuario.id, "transacciones")
    emitir_evento_actualizacion(db, usuario.id, "billeteras")
    db.commit()
    cat = _resolver_cat_display_wpp(entidades.get("categoria"), db, usuario.id)
    return tx, texto_anotado(cat, nombre_wpp(cuenta), cant, cuota, total, cuenta.moneda, primer_v)
