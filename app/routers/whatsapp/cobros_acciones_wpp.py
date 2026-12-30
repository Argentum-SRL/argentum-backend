"""
Consultas de próximo cobro y cambios de estado o arranque del mes por WhatsApp (sueldos S5).
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Sequence
from uuid import UUID

from fastapi import HTTPException

from app.core.config import settings
from app.models.usuario import CicloTipo
from app.routers.whatsapp.cobros_vocab_wpp import concepto_con_articulo, nombra_otro_concepto
from app.routers.whatsapp.cobros_flujos_wpp import (
    OPCIONES_MAXIMAS,
    TEXTO_CONTAME_COBRO,
    a_dicho_in,
    baja,
    buscar_por_concepto,
    dm,
    estado_cobro,
    etiquetas_cobros,
    frase_dia,
    frase_dia_del_mes,
    guardar,
    linea_mes_de_hoy,
    manejar_http,
)
from app.routers.whatsapp.cobros_texto_wpp import PedidoCobro, frase_forma
from app.routers.whatsapp.contexto import ContextoMensaje
from app.schemas.cobros import CobroOut, CobroPatchRequest, CobrosFormaRequest
from app.schemas.usuario import EditarCicloFinanciero
from app.services import cobros_persona_service, usuario_service
from app.services.cobros_esperados_service import cobros_pendientes
from app.services.evento_service import emitir_evento_actualizacion
from app.services.fin_de_mes_service import calcular_fin_de_mes
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from app.services.preguntas_cobro_detectar_service import (
    cargar_contexto,
    emparejar_item,
)
from app.utils.formato import formatear_monto


TEXTO_CONTAME_PARTE = "Cuando te la paguen, contame, así: _cobré 400 mil ayer_."


def _cobro_de_rango(activos: Sequence[CobroOut], moneda: str, prox: date) -> CobroOut | None:
    misma = [c for c in activos if c.moneda == moneda]
    if len(activos) == 1 and activos[0].moneda == moneda:
        c = activos[0]
        if c.forma == "mes" and c.desde_dia is not None and c.hasta_dia is not None:
            return c
    for c in misma:
        if c.forma == "mes" and c.desde_dia is not None and c.hasta_dia is not None:
            d1, d2 = c.desde_dia, c.hasta_dia
            en_rango = (prox.day >= d1 or prox.day <= d2) if d1 > d2 else (d1 <= prox.day <= d2)
            if en_rango:
                return c
    return None


def _linea_proximo(
    prox: date, hoy: date, estimado: bool, activos: Sequence[CobroOut], moneda: str
) -> str:
    d_m = dm(prox)
    if prox > hoy:
        c_rango = _cobro_de_rango(activos, moneda, prox)
        if c_rango is not None:
            return (
                f"Cobrás entre el {c_rango.desde_dia} y el {c_rango.hasta_dia}: "
                f"calculo que el {d_m}."
            )
        if estimado:
            return f"Tu próximo cobro sería cerca del {d_m}."
        dias = (prox - hoy).days
        if dias == 1:
            return f"Tu próximo cobro es mañana, el {d_m}."
        return f"Tu próximo cobro es el {d_m}, en {dias} días."
    if prox == hoy:
        return "Hoy te toca cobrar."
    return f"Tu cobro del {d_m} todavía no entró.\n{TEXTO_CONTAME_COBRO}"


def _falta_una_parte(ctx: ContextoMensaje, hoy: date) -> bool:
    """True si del cobro en pesos que se espera ya entró una parte."""
    habitual = obtener_ingreso_habitual(ctx.db, ctx.usuario, hoy=hoy, moneda="ARS")
    pends = cobros_pendientes(
        ctx.db, ctx.usuario, habitual, hoy, hoy, moneda="ARS", con_estimados=True
    )
    return bool(pends) and pends[0].parcial


def _texto_forma(cobro: CobroOut) -> str:
    frase = f"Cobrás {frase_forma(cobro)}"
    if cobro.forma in ("sin_fecha", "dia_o_trabajo"):
        return f"{frase}, así que no tengo una fecha."
    return f"{frase}."


def _responder_cuando_uno(
    ctx: ContextoMensaje, hoy: date, concepto: str, activos: Sequence[CobroOut]
) -> bool:
    """Contesta por el cobro que nombró; False si alcanza con la respuesta de siempre."""
    cobro = buscar_por_concepto(activos, concepto)
    if cobro is None and concepto == "Sueldo":
        trabajos = [c for c in activos if not nombra_otro_concepto(c.nombre)]
        if len(trabajos) == 1:
            cobro = trabajos[0]
        elif trabajos or not activos:
            return False
    if cobro is None:
        dicho = concepto_con_articulo(concepto)
        texto = f"No tengo anotado cuándo cobrás {dicho}."
        if concepto != "Aguinaldo":
            texto += f"\nContame, por ejemplo: _cobro {dicho} el 10_."
        guardar(ctx, texto, None, "consulta_cuando")
        return True
    if len(activos) == 1:
        return False

    habitual = obtener_ingreso_habitual(ctx.db, ctx.usuario, hoy=hoy, moneda=cobro.moneda)
    pends = cobros_pendientes(
        ctx.db, ctx.usuario, habitual, hoy, hoy + timedelta(days=62),
        moneda=cobro.moneda, con_estimados=True,
    )
    datos = cargar_contexto(ctx.db, ctx.usuario, hoy)
    pend = None
    for p in pends:
        item = emparejar_item(p, cobro.moneda, datos) if datos is not None else None
        if p.cobro_id == str(cobro.id) or (item is not None and str(item.id) == str(cobro.id)):
            pend = p
            break
    if pend is None:
        texto = _texto_forma(cobro)
    elif pend.parcial and pend.fecha < hoy:
        texto = f"Del cobro del {dm(pend.fecha)} todavía falta una parte.\n{TEXTO_CONTAME_PARTE}"
    else:
        texto = _linea_proximo(pend.fecha, hoy, pend.estimado, [cobro], cobro.moneda)
    guardar(ctx, texto, None, "consulta_cuando")
    return True


def responder_cuando(ctx: ContextoMensaje, hoy: date, concepto: str | None = None) -> bool:
    """Contesta cuándo cobra y cuánto le queda libre hasta ese día."""
    activos = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy).cobros
    if concepto is not None and _responder_cuando_uno(ctx, hoy, concepto, activos):
        return True
    r = calcular_fin_de_mes(ctx.db, ctx.usuario, hoy=hoy)

    if r.proximo_ingreso is not None:
        prox = r.proximo_ingreso
        lineas = [_linea_proximo(prox, hoy, r.cobro_estimado, activos, "ARS")]
        if prox < hoy and _falta_una_parte(ctx, hoy):
            lineas = [f"Del cobro del {dm(prox)} todavía falta una parte.", TEXTO_CONTAME_PARTE]
        if prox >= hoy and r.libre_hasta_cobro is not None:
            if r.libre_hasta_cobro >= Decimal("0"):
                m_fmt = formatear_monto(r.libre_hasta_cobro, "ARS", con_decimales=False)
                lineas.append(f"Hasta ese día te quedan {m_fmt} libres.")
            else:
                m_fmt = formatear_monto(abs(r.libre_hasta_cobro), "ARS", con_decimales=False)
                lineas.append(f"Hasta ese día te faltan {m_fmt}.")
        guardar(ctx, "\n".join(lineas), None, "consulta_cuando")
        return True

    res_usd = obtener_ingreso_habitual(ctx.db, ctx.usuario, hoy=hoy, moneda="USD")
    hasta_usd = max(r.fin_ciclo, hoy + timedelta(days=62))
    pends_usd = cobros_pendientes(
        ctx.db, ctx.usuario, res_usd, hoy, hasta_usd, moneda="USD", con_estimados=True
    )
    if pends_usd:
        p0 = pends_usd[0]
        texto = _linea_proximo(p0.fecha, hoy, p0.estimado, activos, "USD")
        guardar(ctx, texto, None, "consulta_cuando")
        return True

    if activos:
        if len(activos) > 1:
            texto = "Cobrás así:\n" + "\n".join(f"- {c.nombre}: {baja(c.texto)}" for c in activos)
        else:
            texto = _texto_forma(activos[0])
        guardar(ctx, texto, None, "consulta_cuando")
        return True

    guardar(
        ctx,
        "Todavía no sé cuándo cobrás.\nContame, por ejemplo: _cobro del 1 al 10_.",
        None,
        "consulta_cuando",
    )
    return True


def iniciar_termino(ctx: ContextoMensaje, pedido: PedidoCobro, hoy: date) -> bool:
    """Inicia la baja de un cobro cuando la persona dejó o cambió de trabajo."""
    activos = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy).cobros
    if not activos:
        texto = "No tengo anotado cómo cobrás."
        if pedido.cambio:
            texto += "\nContame, por ejemplo: _cobro del 1 al 10_."
        guardar(ctx, texto, None, "termino_sin_cobros")
        return True

    objetivo = (
        buscar_por_concepto(activos, pedido.concepto)
        if pedido.concepto
        else (activos[0] if len(activos) == 1 else None)
    )
    if objetivo is None and pedido.concepto and len(activos) == 1:
        objetivo = activos[0]
    if objetivo is not None:
        guardar(
            ctx,
            f"¿Ya no cobrás esto: {objetivo.nombre}, {baja(objetivo.texto)}?",
            estado_cobro("confirmar_termino", cobro_id=str(objetivo.id), cambio=pedido.cambio),
        )
        return True

    mostrados = activos[:OPCIONES_MAXIMAS]
    etiquetas = etiquetas_cobros(mostrados)
    lineas = ["¿Cuál no cobrás más?"]
    lineas.extend(f"{i}. {et}" for i, et in enumerate(etiquetas, 1))
    lineas.append(f"{len(etiquetas) + 1}. Ninguno")
    est = estado_cobro(
        "cual_termino", opciones=[str(c.id) for c in mostrados],
        etiquetas=etiquetas, cambio=pedido.cambio,
    )
    guardar(ctx, "\n".join(lineas), est)
    return True


def ejecutar_termino(
    ctx: ContextoMensaje, cobro_id: str, cambio: bool, hoy: date, conv_id: Any = None
) -> bool:
    """Marca un cobro como terminado."""
    try:
        cobros_persona_service.editar_cobro(
            ctx.db, ctx.usuario, UUID(cobro_id),
            CobroPatchRequest(estado="terminado"), hoy=hoy,
        )
    except HTTPException as exc:
        return manejar_http(ctx, exc, conv_id=conv_id)
    emitir_evento_actualizacion(ctx.db, ctx.usuario.id, "usuario")
    texto = "Listo, ya no lo espero."
    if cambio:
        texto += "\nContame cómo cobrás ahora, así: _cobro del 1 al 10_."
    guardar(ctx, texto, None, "cobro_terminado")
    return True


def iniciar_arranca_cobro(ctx: ContextoMensaje, hoy: date) -> bool:
    """Pide el sí (o con cuál) para que el mes arranque cuando cobra. No cambia nada."""
    if not settings.MES_SIGUE_COBRO:
        return False
    resp = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy)
    pueden = [c for c in resp.cobros if c.puede_arrancar]
    if not pueden:
        guardar(
            ctx,
            "Para eso necesito saber qué día cobrás.\n"
            "Contame, por ejemplo: _cobro del 1 al 10_.",
            None, "arranca_sin_cobros",
        )
        return True
    if len(pueden) == 1:
        if resp.mes_modo == "cobro" and pueden[0].arranca_mes:
            guardar(ctx, "Tu mes ya arranca cuando cobrás.", None, "arranca_ya")
            return True
        guardar(
            ctx,
            f"{linea_mes_de_hoy(ctx.usuario, resp)}\n¿Querés que arranque cuando cobrás?",
            estado_cobro("confirmar_arranca_cobro", cobro_id=str(pueden[0].id)),
        )
        return True

    mostrados = pueden[:OPCIONES_MAXIMAS]
    etiquetas = etiquetas_cobros(mostrados)
    lineas = ["¿Con cuál arranca tu mes?"]
    lineas.extend(f"{i}. {et}" for i, et in enumerate(etiquetas, 1))
    lineas.append(f"{len(etiquetas) + 1}. Siempre el mismo día")
    est = estado_cobro(
        "con_cual_arranca", opciones=[str(c.id) for c in mostrados], etiquetas=etiquetas,
    )
    guardar(ctx, "\n".join(lineas), est)
    return True


def ejecutar_arranca_cobro(
    ctx: ContextoMensaje, cobro_id: str, hoy: date, conv_id: Any = None
) -> bool:
    """Con el sí de la persona, el mes arranca con ese cobro."""
    try:
        cobros_persona_service.editar_cobro(
            ctx.db, ctx.usuario, UUID(cobro_id), CobroPatchRequest(arranca_mes=True), hoy=hoy,
        )
    except HTTPException as exc:
        return manejar_http(ctx, exc, conv_id=conv_id)
    emitir_evento_actualizacion(ctx.db, ctx.usuario.id, "usuario")
    guardar(ctx, "Listo, tu mes arranca cuando cobrás.", None, "arranca_cobro")
    return True


def iniciar_arranca_siempre(ctx: ContextoMensaje, dia: int | None, hoy: date) -> bool:
    """Pide el sí para que el mes arranque siempre un día fijo. No cambia nada."""
    resp = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy)
    de_hoy = frase_dia_del_mes(ctx.usuario)
    pedido = frase_dia(dia) if dia is not None else de_hoy
    if resp.mes_modo != "cobro" and pedido == de_hoy:
        guardar(ctx, f"Tu mes ya arranca siempre {pedido}.", None, "arranca_ya")
        return True
    guardar(
        ctx,
        f"{linea_mes_de_hoy(ctx.usuario, resp)}\n¿Querés que arranque siempre {pedido}?",
        estado_cobro("confirmar_arranca_siempre", dia=dia),
    )
    return True


def ejecutar_arranca_siempre(
    ctx: ContextoMensaje, dia: int | None, hoy: date, conv_id: Any = None
) -> bool:
    """Configura que el mes arranque siempre un día fijo."""
    try:
        resp = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy)
        if resp.mes_modo == "cobro":
            arranca = next((c for c in resp.cobros if c.arranca_mes), None)
            if arranca is not None:
                cobros_persona_service.editar_cobro(
                    ctx.db, ctx.usuario, arranca.id,
                    CobroPatchRequest(arranca_mes=False), hoy=hoy,
                )
            else:
                cobros_persona_service.guardar_forma(
                    ctx.db, ctx.usuario,
                    CobrosFormaRequest(
                        cobros=[a_dicho_in(c, arranca=False) for c in resp.cobros],
                        mes="siempre",
                    ),
                    hoy=hoy,
                )
        if dia is not None:
            cambia_ciclo = (
                ctx.usuario.ciclo_tipo != CicloTipo.DIA_FIJO
                or str(ctx.usuario.ciclo_valor) != str(dia)
                or ctx.usuario.ciclo_ajuste_direccion is not None
            )
            if cambia_ciclo:
                usuario_service.actualizar_ciclo_financiero(
                    ctx.db, ctx.usuario,
                    EditarCicloFinanciero(ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor=str(dia)),
                )
    except HTTPException as exc:
        return manejar_http(ctx, exc, conv_id=conv_id)

    emitir_evento_actualizacion(ctx.db, ctx.usuario.id, "usuario")
    texto = (
        f"Listo, tu mes arranca siempre el {dia}."
        if dia is not None
        else "Listo, tu mes arranca siempre el mismo día."
    )
    guardar(ctx, texto, None, "arranca_siempre")
    return True
