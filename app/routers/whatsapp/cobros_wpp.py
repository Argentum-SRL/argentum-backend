"""
Punto de entrada de cobros por WhatsApp (sueldos S5, sin IA): manejar_cobros y
manejar_respuesta. Las acciones y textos viven en cobros_flujos_wpp y cobros_avisos_wpp.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.entidades import entidad_de_texto
from app.core.reglas_texto_wpp import _sin_cursiva
from app.models.conversacion_wpp import ConversacionWpp
from app.models.respuesta_cobro import RespuestaCobro
from app.routers.whatsapp import deudas_wpp
from app.routers.whatsapp.cobros_acciones_wpp import (
    ejecutar_arranca_cobro,
    ejecutar_arranca_siempre,
    ejecutar_termino,
    iniciar_arranca_cobro,
    iniciar_arranca_siempre,
    iniciar_termino,
    responder_cuando,
)
from app.routers.whatsapp.cobros_avisos_wpp import (
    INTENT_COBRO,
    INTENT_PREGUNTA_COBRO,
)
from app.routers.whatsapp.cobros_cual_wpp import preguntar_cual, responder_cual
from app.routers.whatsapp.cobros_flujos_wpp import (
    TEXTO_CON_ESE_NO,
    TEXTO_DEJO_COMO_ESTABA,
    TEXTO_NO_ANOTO,
    TEXTO_NUMERO_FUERA,
    a_verbo_pasado,
    cancelar,
    cerrar_y_seguir,
    cuando_para_frase,
    elegir_en_lista,
    espera_ese_cobro,
    estado_cobro,
    finalizar_varios,
    forma_a_dicho_in,
    forma_a_dict,
    forma_de_dict,
    guardar as _guardar,
    guardar_una_forma,
    guardar_varios_fijo,
    iniciar_forma,
    iniciar_varios,
    manejar_http,
    moneda_enum,
    monto_para_frase,
    proponer_forma,
    registrar_cobro,
    responder_no_cobro,
)
from app.routers.whatsapp.cobros_texto_wpp import (
    concepto_dicho,
    dia_dicho,
    es_monto_corto,
    frase_forma,
    leer_cobro,
    leer_dos_formas,
    leer_forma,
    leer_monto_dudoso,
    leer_monto_suelto,
    leer_respuesta_ya_cobraste,
    lugar_dicho,
)
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import (
    _buscar_slot_filling_activo,
    _obtener_billeteras_activas,
)
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion, _es_saludo
from app.routers.whatsapp.resolvers_cascada import (
    ALIAS_BILLETERAS,
    _buscar_billetera_en_texto,
)
from app.schemas.cobros import CobrosFormaRequest
from app.services import cobros_persona_service, preguntas_cobro_service
from app.services.cobros_persona_lista_service import puede_arrancar
from app.services.dashboard_service import sigue_al_cobro
from app.services.evento_service import emitir_evento_actualizacion
from app.services.respuestas_cobro_service import leer_clave
from app.services.wpp_interactivos import SI_NO
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

__all__ = ["INTENT_COBRO", "_guardar", "manejar_cobros", "manejar_respuesta"]

MINUTOS_TODAVIA_NO = 30
_TODAVIA_NO_SUELTO = frozenset({"todavia no", "aun no", "no todavia", "todavia nada"})
# Del aviso "¿Ya cobraste?" nunca son la respuesta si se espera otro cobro: pueden ser un gasto
_CONCEPTOS_DUDOSOS = frozenset({"Alquiler", "Plan"})
_INTENTS_SIN_PROPUESTA = (INTENT_COBRO, INTENT_PREGUNTA_COBRO, "saludo", "desconocido")
_NO_SE_MONTO = r"no (?:lo )?se|nose|ni idea|no tengo idea"


def _buscar_ya_cobraste_reciente(db: Session, usuario_id: UUID) -> ConversacionWpp | None:
    limite = datetime.now(timezone.utc) - timedelta(minutes=MINUTOS_TODAVIA_NO)
    return db.execute(
        select(ConversacionWpp)
        .where(
            ConversacionWpp.usuario_id == usuario_id,
            ConversacionWpp.intent_detectado == INTENT_PREGUNTA_COBRO,
            ConversacionWpp.accion_ejecutada.is_(None),
            ConversacionWpp.fecha >= limite,
        )
        .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
    ).scalars().first()


def _hay_propuesta_mas_nueva(ctx: ContextoMensaje, conv: ConversacionWpp) -> bool:
    """
    True si después de `conv` el bot propuso otra cosa que se contesta con sí o no (la foto de un
    ticket, una factura, un repetido). Una operación a la que le falta la cuenta o el monto no cuenta.
    """
    nuevas = ctx.db.execute(
        select(ConversacionWpp).where(
            ConversacionWpp.usuario_id == ctx.usuario.id,
            ConversacionWpp.id != conv.id,
            ConversacionWpp.fecha > conv.fecha,
            ConversacionWpp.accion_ejecutada.is_(None),
            ConversacionWpp.intent_detectado.not_in(_INTENTS_SIN_PROPUESTA),
        )
    ).scalars().all()
    for c in nuevas:
        dicho = _sin_cursiva(c.mensaje_bot or "")
        if c.slot_filling_activo:
            if any(comienzo in dicho for comienzo in SI_NO):
                return True
        elif "?" in dicho:
            return True
    return False


def manejar_cobros(ctx: ContextoMensaje) -> bool:
    """Atiende pedidos nuevos sobre cobros antes del saludo y de la IA."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    hoy = hoy_argentina()
    pedido = leer_cobro(ctx.mensaje_texto, hoy)

    if pedido is None:
        norm = normalizar_texto(ctx.mensaje_texto).strip(" .!?¡¿,")
        if norm in _TODAVIA_NO_SUELTO:
            preg_conv = _buscar_ya_cobraste_reciente(ctx.db, ctx.usuario.id)
            if preg_conv is not None and not _hay_propuesta_mas_nueva(ctx, preg_conv):
                preg_conv.slot_filling_activo = False
                preg_conv.accion_ejecutada = "respondida"
                pid_raw = (preg_conv.entidades or {}).get("pregunta_id")
                pid = UUID(pid_raw) if pid_raw else None
                return responder_no_cobro(
                    ctx, "todavia_no", hoy, preg_id=pid, conv_id=preg_conv.id
                )
        return False

    accion = pedido.accion
    if accion == "cuando":
        return responder_cuando(ctx, hoy, pedido.concepto)
    if accion == "forma" and pedido.forma is not None:
        return iniciar_forma(ctx, pedido.forma, hoy)
    if accion == "varios":
        return iniciar_varios(ctx, pedido, hoy)
    if accion in ("todavia_no", "no_este_mes"):
        return responder_no_cobro(ctx, accion, hoy, concepto=pedido.concepto)
    if accion == "parte":
        if pedido.monto is not None:
            preg = preguntas_cobro_service.obtener_pregunta(
                ctx.db, ctx.usuario, hoy=hoy, commit=False, solo_cobro=True
            )
            if preg is None:
                ctx.db.rollback()
                return False
            return registrar_cobro(
                ctx, pedido.monto, pedido.moneda, pedido.fecha, "una_parte",
                pedido.concepto, ctx.mensaje_texto, hoy=hoy,
                preg_id=preg.id, texto_monto=pedido.texto_monto,
            )
        est = estado_cobro(
            "monto", parte=True, concepto=pedido.concepto,
            fecha=pedido.fecha.isoformat() if pedido.fecha else None,
        )
        _guardar(ctx, "¿Cuánto te pagaron?", est)
        return True
    if accion == "monto_falta":
        est = estado_cobro(
            "monto", parte=False, concepto=pedido.concepto,
            fecha=pedido.fecha.isoformat() if pedido.fecha else None,
        )
        _guardar(ctx, "¿Cuánto te pagaron?" if pedido.resto else "¿Cuánto cobraste?", est)
        return True
    if accion == "adelanto":
        if pedido.monto is None:
            preg_ad = (
                "¿De cuánto fue el vale?"
                if pedido.concepto == "vale"
                else "¿De cuánto fue el adelanto?"
            )
            est = estado_cobro(
                "monto_adelanto", concepto=pedido.concepto,
                fecha=pedido.fecha.isoformat() if pedido.fecha else None,
            )
            _guardar(ctx, preg_ad, est)
            return True
        m_fmt = formatear_monto(pedido.monto, moneda_enum(pedido.moneda), con_decimales=False)
        est = estado_cobro(
            "es_adelanto", monto=str(pedido.monto), moneda=pedido.moneda or "ARS",
            fecha=pedido.fecha.isoformat() if pedido.fecha else None,
        )
        _guardar(ctx, f"¿Es un adelanto de sueldo de {m_fmt}?", est)
        return True
    if accion == "termino":
        return iniciar_termino(ctx, pedido, hoy)
    if accion == "arranca_cobro":
        return iniciar_arranca_cobro(ctx, hoy)
    if accion == "arranca_siempre":
        return iniciar_arranca_siempre(ctx, pedido.dia, hoy)
    if accion == "precio" and pedido.monto is not None:
        m_fmt = formatear_monto(pedido.monto, moneda_enum(pedido.moneda), con_decimales=False)
        est = estado_cobro("confirmar_precio", mensaje_pasado=a_verbo_pasado(ctx.mensaje_texto))
        _guardar(ctx, f"¿Anoto que cobraste {m_fmt}?", est)
        return True
    return False


# ---------------------------------------------------------------- respuestas pendientes


def _otro_lugar(ctx: ContextoMensaje, texto: str, hoy: date) -> bool:
    """True si el monto nombra algo que no es una cuenta ("5000 en el chino"): no es un cobro."""
    lugar = lugar_dicho(texto, hoy)
    if lugar is None or lugar in ALIAS_BILLETERAS or entidad_de_texto(lugar):
        return False
    cuentas = _obtener_billeteras_activas(ctx.usuario.id, ctx.db)
    return _buscar_billetera_en_texto(lugar, cuentas, excluir_efectivo=False) is None


def _moneda_de_pregunta(db: Session, preg_id: UUID | None) -> str:
    """Moneda del cobro de la pregunta pendiente, o ARS si no se puede leer."""
    if preg_id is None:
        return "ARS"
    fila = db.get(RespuestaCobro, preg_id)
    leida = leer_clave(fila.clave) if fila is not None and fila.clave else None
    return leida[0] if leida is not None else "ARS"


def _confirmar_si_dudoso(
    ctx: ContextoMensaje,
    texto: str,
    hoy: date,
    *,
    parte: bool,
    concepto: str | None,
    fecha_prev: date | None,
    preg_id: UUID | None,
) -> bool:
    """Si el monto es un número pelado dudoso, pide confirmación y devuelve True."""
    dudoso = leer_monto_dudoso(texto, hoy)
    if dudoso is None:
        return False
    val, mon_dicha, f_dud = dudoso
    mon = mon_dicha or _moneda_de_pregunta(ctx.db, preg_id)
    if mon == "USD" and val >= Decimal("1000"):
        return False
    fecha_eff = f_dud or fecha_prev
    m_fmt = formatear_monto(val, moneda_enum(mon), con_decimales=False)
    est = estado_cobro(
        "confirmar_monto",
        monto=str(val),
        moneda=mon,
        fecha=fecha_eff.isoformat() if fecha_eff is not None else None,
        parte=parte,
        concepto=concepto,
        pregunta_id=str(preg_id) if preg_id is not None else None,
        texto=texto,
        texto_monto=None,
    )
    _guardar(ctx, f"¿Anoto que cobraste {m_fmt}?", est)
    return True


def _falta_el_monto(
    ctx: ContextoMensaje, conv: ConversacionWpp, estado: dict[str, Any], texto: str, hoy: date
) -> bool:
    """Contestó un día o un número suelto en lugar del monto: se pregunta una sola vez más."""
    es_dia, fecha = dia_dicho(texto, hoy)
    if not es_dia and not es_monto_corto(texto, hoy, cifras=2):
        return False
    if estado.get("reintentos"):
        return cancelar(ctx, conv, TEXTO_NO_ANOTO)
    conv.slot_filling_activo = False
    conv.accion_ejecutada = "respondida"
    nuevo = {**estado, "reintentos": 1}
    if fecha is not None:
        nuevo["fecha"] = fecha.isoformat()
    _guardar(ctx, conv.mensaje_bot, nuevo)
    return True


def _responder_paso_forma_n(
    ctx: ContextoMensaje, conv: ConversacionWpp, estado: dict[str, Any], texto: str, hoy: date
) -> bool:
    paso = estado["paso"]
    total = int(estado.get("total") or 2)
    formas = [forma_de_dict(d) for d in estado.get("formas") or []]

    if _es_cancelacion(texto):
        return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)

    if paso == "forma_1":
        dos = leer_dos_formas(texto)
        if dos is not None:
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            if len(dos) >= total:
                pref = f"El primero, {frase_forma(dos[0])}.\nEl segundo, {frase_forma(dos[1])}."
                return finalizar_varios(ctx, dos[:total], pref, hoy, conv_id=conv.id)
            est = estado_cobro(
                "forma_3", total=total, formas=[forma_a_dict(f) for f in dos], reintentos=0,
            )
            _guardar(
                ctx,
                f"El segundo, {frase_forma(dos[1])}.\n"
                "Contame cómo cobrás el tercero, así: _cobro el 15_.",
                est,
            )
            return True

    leida = leer_forma(texto, suelta=True)
    if leida is None:
        es_primero = int(estado.get("reintentos") or 0) == 0
        if es_primero and not re.search(r"\d", texto) and len(texto.split()) <= 8:
            conv.slot_filling_activo = False
            est = estado_cobro(
                paso, total=total, formas=[forma_a_dict(f) for f in formas], reintentos=1
            )
            _guardar(
                ctx,
                "No te entendí. Contame así: _cobro del 1 al 10_ o _cobro los viernes_.",
                est,
            )
            return True
        return cerrar_y_seguir(ctx, conv)

    formas.append(leida)
    conv.slot_filling_activo = False
    conv.accion_ejecutada = "respondida"
    if len(formas) == 1:
        est = estado_cobro("forma_2", total=total, formas=[forma_a_dict(f) for f in formas], reintentos=0)
        _guardar(
            ctx,
            f"El primero, {frase_forma(leida)}.\n"
            "Contame cómo cobrás el segundo, así: _cobro los viernes_.",
            est,
        )
        return True
    if len(formas) == 2 and total == 3:
        est = estado_cobro("forma_3", total=total, formas=[forma_a_dict(f) for f in formas], reintentos=0)
        _guardar(
            ctx,
            f"El segundo, {frase_forma(leida)}.\n"
            "Contame cómo cobrás el tercero, así: _cobro el 15_.",
            est,
        )
        return True

    etq = "segundo" if len(formas) == 2 else "tercero"
    return finalizar_varios(ctx, formas, f"El {etq}, {frase_forma(leida)}.", hoy, conv_id=conv.id)


def _responder_ya_cobraste(
    ctx: ContextoMensaje, conv: ConversacionWpp, estado: dict[str, Any], texto: str, hoy: date
) -> bool:
    resp = leer_respuesta_ya_cobraste(texto, hoy)
    # Un número suelto de una o dos cifras o un monto con otro destino no contestan el aviso
    if resp is None or re.fullmatch(r"\d{1,2}", texto) or _otro_lugar(ctx, texto, hoy):
        return cerrar_y_seguir(ctx, conv)

    pid_raw = estado.get("pregunta_id")
    preg_id = UUID(pid_raw) if pid_raw else None
    # "300 mil de alquiler" es la respuesta solo si lo que se espera es un alquiler
    if (
        resp.accion in ("si", "parte")
        and resp.concepto in _CONCEPTOS_DUDOSOS
        and not (preg_id and espera_ese_cobro(ctx, preg_id, resp.concepto, hoy))
    ):
        return cerrar_y_seguir(ctx, conv)
    conv.slot_filling_activo = False
    conv.accion_ejecutada = "respondida"

    if resp.accion in ("si", "parte"):
        es_parte = resp.accion == "parte"
        if _confirmar_si_dudoso(
            ctx, texto, hoy,
            parte=es_parte, concepto=resp.concepto, fecha_prev=resp.fecha, preg_id=preg_id,
        ):
            return True
        if resp.monto is not None:
            resp_str = "una_parte" if es_parte else "si"
            if resp.concepto is None and preg_id is not None:
                if preguntar_cual(
                    ctx, resp.monto, resp.moneda, resp.fecha, resp_str, texto, hoy,
                    preg_id=preg_id, texto_monto=resp.texto_monto,
                ):
                    return True
            ctx.db.commit()
            return registrar_cobro(
                ctx, resp.monto, resp.moneda, resp.fecha, resp_str,
                resp.concepto, texto, hoy=hoy, preg_id=preg_id, texto_monto=resp.texto_monto,
                contesta_el_aviso=True,
            )
        est = estado_cobro(
            "monto", parte=es_parte, concepto=resp.concepto,
            fecha=resp.fecha.isoformat() if resp.fecha else None, pregunta_id=pid_raw,
        )
        _guardar(ctx, "¿Cuánto te pagaron?" if es_parte else "¿Cuánto cobraste?", est)
        return True

    return responder_no_cobro(
        ctx, resp.accion, hoy, preg_id=preg_id, conv_id=conv.id, concepto=resp.concepto
    )


def manejar_respuesta(ctx: ContextoMensaje) -> bool:
    """Contesta una pregunta pendiente de cobros; si no corresponde, la cierra y sigue."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    conv = _buscar_slot_filling_activo(ctx.usuario.id, ctx.db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return False
    estado = dict(conv.slot_filling_estado)
    if estado.get("intent_origen") != INTENT_COBRO:
        return False

    texto = ctx.mensaje_texto.strip()
    if _es_saludo(texto):
        return False
    if _hay_propuesta_mas_nueva(ctx, conv):
        return cerrar_y_seguir(ctx, conv)

    hoy = hoy_argentina()
    paso = estado.get("paso")

    if paso == "ya_cobraste":
        return _responder_ya_cobraste(ctx, conv, estado, texto, hoy)

    if paso == "cual_cobraste":
        return responder_cual(ctx, conv, estado, texto, hoy)

    if paso == "confirmar_monto":
        pid_raw = estado.get("pregunta_id")
        preg_id = UUID(pid_raw) if pid_raw else None
        resp_str = "una_parte" if estado.get("parte") else "si"
        f_est = date.fromisoformat(estado["fecha"]) if estado.get("fecha") else None
        concepto_est = estado.get("concepto")

        if _es_confirmacion(texto) or texto == "1":
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            val = Decimal(estado["monto"])
            mon = estado.get("moneda")
            texto_orig = estado.get("texto") or texto
            if concepto_est is None and preg_id is not None:
                if preguntar_cual(
                    ctx, val, mon, f_est, resp_str, texto_orig, hoy,
                    preg_id=preg_id, texto_monto=estado.get("texto_monto"),
                ):
                    return True
            ctx.db.commit()
            return registrar_cobro(
                ctx, val, mon, f_est, resp_str, concepto_est, texto_orig, hoy=hoy,
                preg_id=preg_id, texto_monto=estado.get("texto_monto"),
                contesta_el_aviso=bool(preg_id),
            )

        sin_no = re.sub(r"(?i)^no[\s,]+", "", texto).strip()
        suelto = leer_monto_suelto(sin_no, hoy)
        if suelto is not None and not _otro_lugar(ctx, sin_no, hoy):
            val_n, mon_n, f_n = suelto
            mon_eff = mon_n or _moneda_de_pregunta(ctx.db, preg_id)
            es_dud = (
                leer_monto_dudoso(sin_no, hoy) is not None
                and not (mon_eff == "USD" and val_n >= Decimal("1000"))
            )
            if not es_dud:
                conv.slot_filling_activo = False
                conv.accion_ejecutada = "respondida"
                conc_n = concepto_dicho(sin_no) or concepto_est
                f_eff = f_n or f_est
                if conc_n is None and preg_id is not None:
                    if preguntar_cual(
                        ctx, val_n, mon_n, f_eff, resp_str, sin_no, hoy, preg_id=preg_id,
                    ):
                        return True
                ctx.db.commit()
                return registrar_cobro(
                    ctx, val_n, mon_n, f_eff, resp_str, conc_n, sin_no, hoy=hoy,
                    preg_id=preg_id, contesta_el_aviso=bool(preg_id),
                )
            # Otro número pelado ("1200"): se vuelve a preguntar con el nuevo
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            return _confirmar_si_dudoso(
                ctx, sin_no, hoy, parte=bool(estado.get("parte")),
                concepto=concepto_dicho(sin_no) or concepto_est, fecha_prev=f_est, preg_id=preg_id,
            )

        if _es_cancelacion(texto) or texto == "2":
            return cancelar(ctx, conv, TEXTO_NO_ANOTO)
        return cerrar_y_seguir(ctx, conv)

    if paso == "confirmar_forma":
        forma = forma_de_dict(estado["forma"])
        if _es_confirmacion(texto) or texto == "1":
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            return guardar_una_forma(
                ctx, forma, estado.get("objetivo_id"), bool(estado.get("sumar")),
                hoy, conv_id=conv.id,
            )
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)
        otra = leer_forma(re.sub(r"(?i)^no[\s,]+", "", texto).strip(), suelta=True)
        if otra is not None:
            conv.slot_filling_activo = False
            activos = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy).cobros
            obj_id = estado.get("objetivo_id")
            obj = next((c for c in activos if str(c.id) == obj_id), None) if obj_id else None
            return proponer_forma(ctx, otra, objetivo=obj, sumar=bool(estado.get("sumar")))
        return cerrar_y_seguir(ctx, conv)

    if paso == "cual_forma":
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)
        etiquetas, opciones = estado.get("etiquetas") or [], estado.get("opciones") or []
        elec = elegir_en_lista(texto, etiquetas, ("es otro cobro", "otro cobro", "otro", "nuevo"))
        if elec == "fuera":
            conv.slot_filling_activo = False
            _guardar(ctx, TEXTO_NUMERO_FUERA.format(n=len(etiquetas) + 1), estado)
            return True
        if elec is None:
            return cerrar_y_seguir(ctx, conv)
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "respondida"
        forma = forma_de_dict(estado["forma"])
        if elec != "ultima" and not puede_arrancar(forma.forma) and sigue_al_cobro(ctx.usuario):
            activos = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy).cobros
            obj = next((c for c in activos if str(c.id) == opciones[elec]), None)
            if obj is not None and obj.arranca_mes:
                return proponer_forma(ctx, forma, objetivo=obj, sumar=False)
        return guardar_una_forma(
            ctx, forma, None if elec == "ultima" else opciones[elec],
            elec == "ultima", hoy, conv_id=conv.id,
        )

    if paso in ("forma_1", "forma_2", "forma_3"):
        return _responder_paso_forma_n(ctx, conv, estado, texto, hoy)

    if paso == "con_cual":
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)
        etiquetas, candidatos = estado.get("etiquetas") or [], estado.get("candidatos") or []
        elec = elegir_en_lista(
            texto, etiquetas, ("siempre", "ninguno", "el mismo dia", "siempre el mismo dia"),
        )
        if elec in ("fuera", "no_puede"):
            conv.slot_filling_activo = False
            aviso = TEXTO_NUMERO_FUERA if elec == "fuera" else TEXTO_CON_ESE_NO
            _guardar(ctx, aviso.format(n=len(etiquetas) + 1), estado)
            return True
        if elec is None:
            return cerrar_y_seguir(ctx, conv)
        formas = [forma_de_dict(d) for d in estado.get("formas") or []]
        arr_idx = None if elec == "ultima" else candidatos[elec]
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "respondida"
        try:
            resp = cobros_persona_service.guardar_forma(
                ctx.db, ctx.usuario,
                CobrosFormaRequest(
                    cobros=[forma_a_dicho_in(f, arranca=(i == arr_idx)) for i, f in enumerate(formas)],
                    mes="siempre" if arr_idx is None else "cuando_cobro",
                ),
                hoy=hoy,
            )
        except HTTPException as exc:
            return manejar_http(ctx, exc, conv_id=conv.id)
        emitir_evento_actualizacion(ctx.db, ctx.usuario.id, "usuario")
        pal = "dos" if len(formas) == 2 else "tres"
        _guardar(ctx, f"Listo, guardé tus {pal} cobros.\n{resp.mes_texto}", None, "varios_guardados")
        return True

    if paso == "monto":
        norm_m = normalizar_texto(texto).strip(" .!?¡¿,")
        if _es_cancelacion(texto) or re.fullmatch(_NO_SE_MONTO, norm_m):
            return cancelar(ctx, conv, TEXTO_NO_ANOTO)
        pid_raw = estado.get("pregunta_id")
        if norm_m in _TODAVIA_NO_SUELTO:
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            return responder_no_cobro(
                ctx, "todavia_no", hoy, preg_id=UUID(pid_raw) if pid_raw else None,
                conv_id=conv.id, concepto=estado.get("concepto"),
            )
        if _falta_el_monto(ctx, conv, estado, texto, hoy):
            return True
        suelto = leer_monto_suelto(texto, hoy)
        if suelto is None or _otro_lugar(ctx, texto, hoy):
            return cerrar_y_seguir(ctx, conv)
        val, mon, f_m = suelto
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "respondida"
        preg_id = UUID(pid_raw) if pid_raw else None
        es_parte = bool(estado.get("parte"))
        concepto = concepto_dicho(texto) or estado.get("concepto")
        f_est = date.fromisoformat(estado["fecha"]) if estado.get("fecha") else None
        if _confirmar_si_dudoso(
            ctx, texto, hoy,
            parte=es_parte, concepto=concepto, fecha_prev=f_est, preg_id=preg_id,
        ):
            return True
        resp_str = "una_parte" if es_parte else "si"
        f_eff = f_m or f_est
        if concepto is None and preg_id is not None:
            if preguntar_cual(
                ctx, val, mon, f_eff, resp_str, texto, hoy, preg_id=preg_id,
            ):
                return True
        ctx.db.commit()
        return registrar_cobro(
            ctx, val, mon, f_eff, resp_str, concepto, texto, hoy=hoy,
            preg_id=preg_id, contesta_el_aviso=bool(preg_id),
        )

    if paso == "monto_adelanto":
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_NO_ANOTO)
        if _falta_el_monto(ctx, conv, estado, texto, hoy):
            return True
        suelto = leer_monto_suelto(texto, hoy)
        if suelto is None or _otro_lugar(ctx, texto, hoy):
            return cerrar_y_seguir(ctx, conv)
        val, mon, f_m = suelto
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "respondida"
        ctx.db.commit()
        f_est = date.fromisoformat(estado["fecha"]) if estado.get("fecha") else None
        m_str = monto_para_frase(val, mon)
        f_str = cuando_para_frase(f_m or f_est, hoy)
        ctx.mensaje_texto = f"me dieron un adelanto de {m_str}{f_str}"
        return deudas_wpp.manejar_deuda(ctx)

    if paso == "es_adelanto":
        m_val = Decimal(estado["monto"])
        f_est = date.fromisoformat(estado["fecha"]) if estado.get("fecha") else None
        m_str = monto_para_frase(m_val, estado.get("moneda"))
        f_str = cuando_para_frase(f_est, hoy)
        if _es_confirmacion(texto) or texto == "1":
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            ctx.db.commit()
            ctx.mensaje_texto = f"me dieron un adelanto de {m_str}{f_str}"
            return deudas_wpp.manejar_deuda(ctx)
        if _es_cancelacion(texto) or texto == "2":
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            ctx.db.commit()
            ctx.mensaje_texto = f"cobré {m_str}{f_str}"
            if ctx.transcripcion is not None:
                ctx.transcripcion = ctx.mensaje_texto
            return False
        return cerrar_y_seguir(ctx, conv)

    if paso == "confirmar_termino":
        if _es_confirmacion(texto) or texto == "1":
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            return ejecutar_termino(
                ctx, estado["cobro_id"], bool(estado.get("cambio")), hoy, conv_id=conv.id
            )
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)
        return cerrar_y_seguir(ctx, conv)

    if paso == "cual_termino":
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)
        etiquetas, opciones = estado.get("etiquetas") or [], estado.get("opciones") or []
        elec = elegir_en_lista(texto, etiquetas, ("ninguno", "ninguna"))
        if elec == "fuera":
            conv.slot_filling_activo = False
            _guardar(ctx, TEXTO_NUMERO_FUERA.format(n=len(etiquetas) + 1), estado)
            return True
        if elec is None:
            return cerrar_y_seguir(ctx, conv)
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "respondida"
        if elec == "ultima":
            _guardar(ctx, TEXTO_DEJO_COMO_ESTABA, None)
            return True
        return ejecutar_termino(
            ctx, opciones[elec], bool(estado.get("cambio")), hoy, conv_id=conv.id
        )

    if paso == "con_cual_arranca":
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)
        etiquetas, opciones = estado.get("etiquetas") or [], estado.get("opciones") or []
        elec = elegir_en_lista(
            texto, etiquetas, ("siempre", "ninguno", "el mismo dia", "siempre el mismo dia"),
        )
        if elec == "fuera":
            conv.slot_filling_activo = False
            _guardar(ctx, TEXTO_NUMERO_FUERA.format(n=len(etiquetas) + 1), estado)
            return True
        if elec is None:
            return cerrar_y_seguir(ctx, conv)
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "respondida"
        if elec == "ultima":
            return ejecutar_arranca_siempre(ctx, None, hoy, conv_id=conv.id)
        return ejecutar_arranca_cobro(ctx, opciones[elec], hoy, conv_id=conv.id)

    if paso in ("confirmar_arranca_cobro", "confirmar_arranca_siempre", "confirmar_varios"):
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_DEJO_COMO_ESTABA)
        if not (_es_confirmacion(texto) or texto == "1"):
            return cerrar_y_seguir(ctx, conv)
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "respondida"
        if paso == "confirmar_arranca_cobro":
            return ejecutar_arranca_cobro(ctx, estado["cobro_id"], hoy, conv_id=conv.id)
        if paso == "confirmar_arranca_siempre":
            return ejecutar_arranca_siempre(ctx, estado.get("dia"), hoy, conv_id=conv.id)
        formas = [forma_de_dict(d) for d in estado["formas"]]
        return guardar_varios_fijo(ctx, formas, hoy, conv_id=conv.id)

    if paso == "confirmar_precio":
        if _es_confirmacion(texto) or texto == "1":
            conv.slot_filling_activo = False
            conv.accion_ejecutada = "respondida"
            ctx.db.commit()
            ctx.mensaje_texto = estado["mensaje_pasado"]
            if ctx.transcripcion is not None:
                ctx.transcripcion = ctx.mensaje_texto
            return False
        if _es_cancelacion(texto):
            return cancelar(ctx, conv, TEXTO_NO_ANOTO)
        return cerrar_y_seguir(ctx, conv)

    return cerrar_y_seguir(ctx, conv)
