"""
Utilidades, guardado de formas, varios cobros, atrasos y registro de cobros por WhatsApp (S5).

Usado por cobros_wpp.py y cobros_acciones_wpp.py.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import Any, Sequence
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.reglas_texto_wpp import _sin_cursiva
from app.models.billetera import Billetera
from app.models.categoria import Categoria
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.subcategoria import Subcategoria
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.cobros_avisos_wpp import INTENT_COBRO
from app.routers.whatsapp.cobros_texto_wpp import (
    FormaLeida,
    PedidoCobro,
    frase_forma,
    lugar_dicho,
)
from app.routers.whatsapp.cobros_vocab_wpp import nombra_concepto, nombra_otro_concepto
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.routers.whatsapp.db_lookups import PLAZO_EXPIRACION_ESTADO_MINUTOS
from app.schemas.cobros import (
    CobroDichoIn,
    CobroOut,
    CobroPatchRequest,
    CobrosFormaRequest,
    CobrosResponse,
    RespuestaPreguntaIn,
)
from app.services import (
    cobros_persona_service,
    preguntas_cobro_service,
    whatsapp_service,
)
from app.services.cobros_persona_lista_service import puede_arrancar
from app.services.cobros_textos_service import DIA_SIN_COBRO, texto_deja_de_arrancar
from app.services.dashboard_service import sigue_al_cobro
from app.services.evento_service import emitir_evento_actualizacion
from app.utils.texto import normalizar_texto

OPCIONES_MAXIMAS = 8

TEXTO_DEJO_COMO_ESTABA = "Listo, lo dejo como estaba."
TEXTO_NO_ANOTO = "Listo, no lo anoto."
TEXTO_NO_ANOTE_NADA = "Listo, no anoté nada."
TEXTO_CONTAME_COBRO = "Cuando cobres, contame, así: _cobré 850 mil ayer_."
TEXTO_SIGUE_EN_PIE = "La pregunta de arriba sigue en pie."
TEXTO_CON_ESE_NO = "Con ese no se puede. Elegí del 1 al {n}."
TEXTO_NUMERO_FUERA = "Ese número no está en la lista. Elegí del 1 al {n}."

_ORDINALES = ("El primero", "El segundo", "El tercero")


def moneda_enum(raw: str | None) -> Moneda:
    return Moneda.USD if raw == "USD" else Moneda.ARS


def baja(texto: str) -> str:
    return texto[0].lower() + texto[1:] if texto else ""


def dm(fecha: date) -> str:
    return f"{fecha.day}/{fecha.month}"


def clave_nombre(nombre: str) -> str:
    norm = normalizar_texto(nombre)
    return "jubilacion" if norm == "jubi" else norm


def _texto_http(exc: HTTPException) -> str:
    det = str(exc.detail or "Hubo un problema. Probá de nuevo en un rato.")
    return det.replace("billetera", "cuenta").replace("Billetera", "Cuenta")


def forma_a_dict(f: FormaLeida) -> dict[str, Any]:
    return {
        "forma": f.forma,
        "regla": f.regla,
        "ajuste": f.ajuste,
        "desde_dia": f.desde_dia,
        "hasta_dia": f.hasta_dia,
        "dia_semana": f.dia_semana,
        "nombre": f.nombre,
        "moneda": f.moneda,
    }


def forma_de_dict(d: dict[str, Any]) -> FormaLeida:
    return FormaLeida(
        forma=d["forma"],
        regla=d.get("regla"),
        ajuste=d.get("ajuste"),
        desde_dia=d.get("desde_dia"),
        hasta_dia=d.get("hasta_dia"),
        dia_semana=d.get("dia_semana"),
        nombre=d.get("nombre"),
        moneda=d.get("moneda"),
    )


def misma_forma(c: CobroOut, f: FormaLeida) -> bool:
    return (
        c.forma == f.forma
        and c.regla == f.regla
        and c.ajuste == f.ajuste
        and c.desde_dia == f.desde_dia
        and c.hasta_dia == f.hasta_dia
        and c.dia_semana == f.dia_semana
    )


def a_dicho_in(c: CobroOut, arranca: bool | None = None) -> CobroDichoIn:
    return CobroDichoIn(
        nombre=c.nombre,
        forma=c.forma,
        regla=c.regla,
        ajuste=c.ajuste,
        desde_dia=c.desde_dia,
        hasta_dia=c.hasta_dia,
        dia_semana=c.dia_semana,
        moneda=c.moneda,
        arranca_mes=c.arranca_mes if arranca is None else arranca,
    )


def forma_a_dicho_in(f: FormaLeida, arranca: bool = False) -> CobroDichoIn:
    return CobroDichoIn(
        nombre=f.nombre,
        forma=f.forma,
        regla=f.regla,
        ajuste=f.ajuste,
        desde_dia=f.desde_dia,
        hasta_dia=f.hasta_dia,
        dia_semana=f.dia_semana,
        moneda=f.moneda or "ARS",
        arranca_mes=arranca,
    )


def etiquetas_cobros(cobros: Sequence[Any]) -> list[str]:
    conteo: dict[str, int] = {}
    for c in cobros:
        cl = clave_nombre(c.nombre)
        conteo[cl] = conteo.get(cl, 0) + 1
    return [
        f"{c.nombre}, {baja(c.texto)}" if conteo[clave_nombre(c.nombre)] > 1 else c.nombre
        for c in cobros
    ]


def elegir_en_lista(
    texto: str, etiquetas: Sequence[str], extras_ultima: tuple[str, ...]
) -> int | str | None:
    """Interpreta una elección por número, nombre u ordinal en una lista numerada."""
    n_tot = len(etiquetas) + 1
    if re.fullmatch(r"\d{1,2}", texto):
        num = int(texto)
        if not 1 <= num <= n_tot:
            return "fuera"
        return "ultima" if num == n_tot else num - 1

    norm = normalizar_texto(texto).strip(" .!?¡¿,")
    if norm in extras_ultima:
        return "ultima"

    ord_map = {
        "el primero": 0, "primero": 0, "la primera": 0, "primera": 0,
        "el segundo": 1, "segundo": 1, "la segunda": 1, "segunda": 1,
        "el tercero": 2, "tercero": 2, "la tercera": 2, "tercera": 2,
    }
    for idx, et in enumerate(etiquetas):
        if norm in (normalizar_texto(et), normalizar_texto(et.split(",")[0])):
            return idx
    if norm in ord_map:
        # "El segundo" nombra al segundo cobro: si no está en la lista, no puede arrancar el mes
        if any(et in ("El primero", "El segundo", "El tercero") for et in etiquetas):
            return "no_puede"
        if ord_map[norm] < len(etiquetas):
            return ord_map[norm]
    return None


def cerrar_y_seguir(ctx: ContextoMensaje, conv: ConversacionWpp) -> bool:
    """Cierra la pregunta pendiente y deja seguir el mensaje por el flujo normal."""
    conv.slot_filling_activo = False
    ctx.db.commit()
    return False


def cancelar(ctx: ContextoMensaje, conv: ConversacionWpp, mensaje: str) -> bool:
    """Cancela la pregunta pendiente y contesta con `mensaje`."""
    conv.slot_filling_activo = False
    conv.accion_ejecutada = "cancelada"
    guardar(ctx, mensaje, None)
    return True


def buscar_por_concepto(activos: Sequence[CobroOut], concepto: str) -> CobroOut | None:
    cl = clave_nombre(concepto)
    exacto = next((c for c in activos if clave_nombre(c.nombre) == cl), None)
    return exacto or next((c for c in activos if nombra_concepto(c.nombre, concepto)), None)


def frase_dia_del_mes(usuario: Usuario) -> str:
    """El día fijo en que arranca su mes: "el 15 de cada mes", "el último día hábil"."""
    if not usuario.ciclo_tipo or not usuario.ciclo_valor:
        return frase_dia(1)
    ajuste = usuario.ciclo_ajuste_direccion
    return frase_forma(FormaLeida(
        forma="mes", regla=str(usuario.ciclo_valor), ajuste=ajuste.value if ajuste else None
    ))


def frase_dia(dia: int) -> str:
    return f"el {dia} de cada mes"


def linea_mes_de_hoy(usuario: Usuario, resp: CobrosResponse) -> str:
    """Cuándo arranca el mes hoy, para mostrarlo antes de pedir el sí."""
    if resp.mes_modo != "cobro":
        cuando = frase_dia_del_mes(usuario)
    elif any(c.arranca_mes for c in resp.cobros):
        cuando = "cuando cobrás"
    else:
        cuando = "con el cobro que más te paga"
    return f"Ahora tu mes arranca {cuando}."


def _mes_conservado(resp: CobrosResponse) -> str:
    if resp.mes_modo == "fijo":
        return "siempre"
    return "cuando_cobro" if any(c.arranca_mes for c in resp.cobros) else "el_que_mas_paga"


def _hay_otra_operacion_a_medias(db: Session, usuario_id: UUID) -> bool:
    limite = datetime.now(timezone.utc) - timedelta(minutes=PLAZO_EXPIRACION_ESTADO_MINUTOS)
    activas = db.execute(
        select(ConversacionWpp)
        .where(
            ConversacionWpp.usuario_id == usuario_id,
            ConversacionWpp.slot_filling_activo.is_(True),
            ConversacionWpp.fecha >= limite,
        )
        .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
    ).scalars().all()
    for c in activas:
        est = c.slot_filling_estado if isinstance(c.slot_filling_estado, dict) else {}
        if est.get("intent_origen") != INTENT_COBRO:
            return True
    return False


def estado_cobro(paso: str, **datos: Any) -> dict[str, Any]:
    return {"intent_origen": INTENT_COBRO, "paso": paso, "datos_faltantes": [paso], **datos}


def guardar(
    ctx: ContextoMensaje,
    texto: str,
    estado: dict[str, Any] | None,
    accion: str | None = None,
) -> None:
    """Guarda el intercambio (con pregunta pendiente si hay estado) y responde."""
    salida = texto
    if (
        estado is None
        and "?" not in _sin_cursiva(salida)
        and _hay_otra_operacion_a_medias(ctx.db, ctx.usuario.id)
    ):
        salida = f"{salida}\n{TEXTO_SIGUE_EN_PIE}"

    ctx.db.add(
        ConversacionWpp(
            usuario_id=ctx.usuario.id,
            wamid=ctx.wamid,
            mensaje_usuario=ctx.mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=salida,
            intent_detectado=INTENT_COBRO,
            entidades=estado or {},
            accion_ejecutada=accion,
            confianza=Decimal("1.000"),
            slot_filling_activo=estado is not None,
            slot_filling_estado=estado,
        )
    )
    ctx.db.commit()
    whatsapp_service.enviar_whatsapp(ctx.from_number, salida)


def manejar_http(ctx: ContextoMensaje, exc: HTTPException, conv_id: Any = None) -> bool:
    ctx.db.rollback()
    if conv_id is not None:
        c = ctx.db.get(ConversacionWpp, conv_id)
        if c is not None:
            c.slot_filling_activo = False
            c.accion_ejecutada = "error"
    guardar(ctx, _texto_http(exc), None, "error_cobro")
    return True


def monto_para_frase(monto: Decimal, moneda: str | None) -> str:
    num = str(int(monto)) if monto == int(monto) else str(monto)
    return f"{num} dólares" if moneda == "USD" else num


def cuando_para_frase(fecha: date | None, hoy: date) -> str:
    if fecha is None or fecha == hoy:
        return ""
    if fecha == hoy - timedelta(days=1):
        return " ayer"
    return f" el {fecha.day}/{fecha.month}"


def a_verbo_pasado(texto: str) -> str:
    limpio = re.sub(r"[¿?]", "", texto).strip()
    return re.sub(r"\bcobro\b", "cobré", limpio, count=1, flags=re.IGNORECASE)


# ---------------------------------------------------------------- 2 y 3: forma y varios


def proponer_forma(
    ctx: ContextoMensaje,
    forma: FormaLeida,
    objetivo: CobroOut | None = None,
    sumar: bool = False,
) -> bool:
    frase = frase_forma(forma)
    if objetivo is None and forma.moneda == "USD":
        frase += " en dólares"
    if objetivo is not None and misma_forma(objetivo, forma):
        guardar(ctx, f"Ya lo tengo así: cobrás {frase}.", None, "forma_igual")
        return True

    texto = f"¿Cobrás {frase}?"
    if objetivo is None and not sumar and not puede_arrancar(forma.forma) and sigue_al_cobro(ctx.usuario):
        # Con el sí de esta pregunta el mes deja de arrancar al cobrar: se avisa antes
        texto = f"Con eso tu mes va a arrancar siempre {frase_dia_del_mes(ctx.usuario)}.\n{texto}"
    if objetivo is not None:
        if objetivo.arranca_mes and sigue_al_cobro(ctx.usuario) and not puede_arrancar(forma.forma):
            texto = f"{texto_deja_de_arrancar()}\n{texto}"
        texto = f"Ahora tengo {objetivo.nombre}: {baja(objetivo.texto)}.\n{texto}"
    elif sumar and forma.nombre:
        texto = f"Lo sumo como otro cobro: {forma.nombre}.\n{texto}"
    est = estado_cobro(
        "confirmar_forma",
        forma=forma_a_dict(forma),
        objetivo_id=str(objetivo.id) if objetivo is not None else None,
        sumar=sumar,
    )
    guardar(ctx, texto, est)
    return True


def guardar_una_forma(
    ctx: ContextoMensaje,
    forma: FormaLeida,
    objetivo_id: str | None,
    sumar: bool,
    hoy: date,
    conv_id: Any = None,
) -> bool:
    try:
        if objetivo_id is not None:
            patch: dict[str, Any] = {
                "forma": forma.forma,
                "regla": forma.regla,
                "ajuste": forma.ajuste,
                "desde_dia": forma.desde_dia,
                "hasta_dia": forma.hasta_dia,
                "dia_semana": forma.dia_semana,
            }
            activos = cobros_persona_service.obtener_cobros(
                ctx.db, ctx.usuario, hoy=hoy
            ).cobros
            actual = next((c for c in activos if str(c.id) == objetivo_id), None)
            if (
                actual is not None
                and actual.arranca_mes
                and sigue_al_cobro(ctx.usuario)
                and not puede_arrancar(forma.forma)
            ):
                patch["arranca_mes"] = False
                patch["mes_dia"] = DIA_SIN_COBRO
            cobros_persona_service.editar_cobro(
                ctx.db,
                ctx.usuario,
                UUID(objetivo_id),
                CobroPatchRequest(**patch),
                hoy=hoy,
            )
        elif sumar:
            resp = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy)
            lista = [a_dicho_in(c) for c in resp.cobros] + [forma_a_dicho_in(forma)]
            cobros_persona_service.guardar_forma(
                ctx.db, ctx.usuario,
                CobrosFormaRequest(cobros=lista, mes=_mes_conservado(resp)),
                hoy=hoy,
            )
        else:
            resp = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy)
            mes = (
                "cuando_cobro"
                if resp.mes_modo == "cobro" and puede_arrancar(forma.forma)
                else "siempre"
            )
            cobros_persona_service.guardar_forma(
                ctx.db, ctx.usuario,
                CobrosFormaRequest(
                    cobros=[forma_a_dicho_in(forma, arranca=(mes == "cuando_cobro"))],
                    mes=mes,
                ),
                hoy=hoy,
            )
    except HTTPException as exc:
        return manejar_http(ctx, exc, conv_id=conv_id)

    emitir_evento_actualizacion(ctx.db, ctx.usuario.id, "usuario")
    guardar(ctx, f"Listo, guardé que cobrás {frase_forma(forma)}.", None, "forma_guardada")
    return True


def iniciar_forma(ctx: ContextoMensaje, forma: FormaLeida, hoy: date) -> bool:
    activos = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy).cobros
    if forma.moneda == "USD":
        en_dolares = [c for c in activos if c.moneda == "USD"]
        if not en_dolares:
            return proponer_forma(ctx, forma, objetivo=None, sumar=bool(activos))
        activos = en_dolares
    if forma.nombre:
        match = buscar_por_concepto(activos, forma.nombre)
        if match is not None:
            return proponer_forma(ctx, forma, objetivo=match, sumar=False)
        return proponer_forma(ctx, forma, objetivo=None, sumar=bool(activos))

    if len(activos) == 0:
        return proponer_forma(ctx, forma, objetivo=None, sumar=False)
    if len(activos) == 1:
        return proponer_forma(ctx, forma, objetivo=activos[0], sumar=False)

    mostrados = activos[:OPCIONES_MAXIMAS]
    etiquetas = etiquetas_cobros(mostrados)
    lineas = [f"¿Cuál cobrás {frase_forma(forma)}?"]
    lineas.extend(f"{i}. {et}" for i, et in enumerate(etiquetas, 1))
    lineas.append(f"{len(etiquetas) + 1}. Es otro cobro")
    est = estado_cobro(
        "cual_forma", forma=forma_a_dict(forma),
        opciones=[str(c.id) for c in mostrados], etiquetas=etiquetas,
    )
    guardar(ctx, "\n".join(lineas), est)
    return True


def guardar_varios_fijo(
    ctx: ContextoMensaje, formas: list[FormaLeida], hoy: date, conv_id: Any = None
) -> bool:
    """Guarda dos o tres cobros con el mes arrancando siempre el mismo día."""
    try:
        resp = cobros_persona_service.guardar_forma(
            ctx.db, ctx.usuario,
            CobrosFormaRequest(cobros=[forma_a_dicho_in(f) for f in formas], mes="siempre"),
            hoy=hoy,
        )
    except HTTPException as exc:
        return manejar_http(ctx, exc, conv_id=conv_id)
    emitir_evento_actualizacion(ctx.db, ctx.usuario.id, "usuario")
    pal = "dos" if len(formas) == 2 else "tres"
    guardar(ctx, f"Listo, guardé tus {pal} cobros.\n{resp.mes_texto}", None, "varios_guardados")
    return True


def finalizar_varios(
    ctx: ContextoMensaje,
    formas: list[FormaLeida],
    prefijo: str,
    hoy: date,
    conv_id: Any = None,
) -> bool:
    candidatos = [
        (i, f)
        for i, f in enumerate(formas)
        if settings.MES_SIGUE_COBRO and puede_arrancar(f.forma)
    ]
    if not candidatos:
        if sigue_al_cobro(ctx.usuario):
            hoy_tiene = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy)
            lineas_mes = [prefijo] if prefijo else []
            lineas_mes.append(linea_mes_de_hoy(ctx.usuario, hoy_tiene))
            lineas_mes.append(f"¿Querés que arranque siempre {frase_dia_del_mes(ctx.usuario)}?")
            est_mes = estado_cobro("confirmar_varios", formas=[forma_a_dict(f) for f in formas])
            guardar(ctx, "\n".join(lineas_mes), est_mes)
            return True
        return guardar_varios_fijo(ctx, formas, hoy, conv_id=conv_id)

    nombres = [clave_nombre(f.nombre) for _, f in candidatos if f.nombre]
    etiquetas = [
        f.nombre if (f.nombre and nombres.count(clave_nombre(f.nombre)) == 1) else _ORDINALES[i]
        for i, f in candidatos
    ]
    lineas = [prefijo] if prefijo else []
    lineas.append("¿Con cuál arranca tu mes?")
    lineas.extend(f"{n}. {et}" for n, et in enumerate(etiquetas, 1))
    lineas.append(f"{len(etiquetas) + 1}. Siempre el mismo día")
    est = estado_cobro(
        "con_cual", formas=[forma_a_dict(f) for f in formas],
        candidatos=[i for i, _ in candidatos], etiquetas=etiquetas,
    )
    guardar(ctx, "\n".join(lineas), est)
    return True


def iniciar_varios(ctx: ContextoMensaje, pedido: PedidoCobro, hoy: date) -> bool:
    activos = cobros_persona_service.obtener_cobros(ctx.db, ctx.usuario, hoy=hoy).cobros
    if len(activos) >= 2:
        lineas = ["Ya tengo anotados estos:"]
        lineas.extend(f"- {c.nombre}: {baja(c.texto)}" for c in activos)
        lineas.append("Para cambiar uno, contame, por ejemplo: _cobro los viernes_.")
        guardar(ctx, "\n".join(lineas), None, "varios_existentes")
        return True

    total = pedido.cuantos or 2
    if pedido.formas:
        formas = list(pedido.formas)
        if len(formas) >= total:
            return finalizar_varios(ctx, formas[:total], "", hoy)
        est = estado_cobro("forma_3", total=total, formas=[forma_a_dict(f) for f in formas], reintentos=0)
        guardar(
            ctx,
            f"El segundo, {frase_forma(formas[1])}.\n"
            "Contame cómo cobrás el tercero, así: _cobro el 15_.",
            est,
        )
        return True

    est = estado_cobro("forma_1", total=total, formas=[], reintentos=0)
    guardar(ctx, "Contame cómo cobrás el primero, así: _cobro del 1 al 10_.", est)
    return True


# ---------------------------------------------------------------- 4 y 7: no cobro y registro


def responder_no_cobro(
    ctx: ContextoMensaje,
    accion: str,
    hoy: date,
    preg_id: UUID | None = None,
    conv_id: Any = None,
    concepto: str | None = None,
) -> bool:
    """Guarda que ese cobro no entró; si nombró otro ("me deben el alquiler"), no contesta nada."""
    try:
        objetivo_id = preg_id
        if objetivo_id is None:
            preg = preguntas_cobro_service.obtener_pregunta(
                ctx.db, ctx.usuario, hoy=hoy, solo_cobro=True
            )
            objetivo_id = preg.id if preg is not None else None
        if objetivo_id is not None and concepto is not None and not espera_ese_cobro(
            ctx, objetivo_id, concepto, hoy
        ):
            objetivo_id = None
        if objetivo_id is not None:
            preguntas_cobro_service.responder(
                ctx.db, ctx.usuario, objetivo_id,
                RespuestaPreguntaIn(respuesta=accion), hoy=hoy,
            )
    except HTTPException:
        ctx.db.rollback()
        if conv_id is not None:
            c = ctx.db.get(ConversacionWpp, conv_id)
            if c is not None:
                c.slot_filling_activo = False
                c.accion_ejecutada = "respondida"

    if accion == "no_este_mes":
        guardar(ctx, TEXTO_NO_ANOTE_NADA, None, accion)
    else:
        guardar(ctx, f"{TEXTO_NO_ANOTE_NADA}\n{TEXTO_CONTAME_COBRO}", None, accion)
    return True


def _concepto_compatible(concepto: str | None, nombre_alta: str | None) -> bool:
    """True si lo que nombró puede ser el cobro que se espera. "Sueldo" vale para cualquier trabajo."""
    if concepto is None or concepto == "Sueldo":
        return not nombra_otro_concepto(nombre_alta)
    return nombra_concepto(nombre_alta, concepto)


def espera_ese_cobro(ctx: ContextoMensaje, preg_id: UUID, concepto: str, hoy: date) -> bool:
    """True si la pregunta es por el cobro que nombró la persona."""
    nombre = preguntas_cobro_service.nombre_de_pregunta(ctx.db, ctx.usuario, preg_id, hoy=hoy)
    return nombre is not None and _concepto_compatible(concepto, nombre)


def _categoria_de_alta(db: Session, cat_id: UUID | None, sub_id: UUID | None) -> str:
    cat = db.get(Categoria, cat_id) if cat_id else None
    sub = db.get(Subcategoria, sub_id) if sub_id else None
    if cat and sub:
        return f"{cat.nombre} > {sub.nombre}"
    return cat.nombre if cat else "Otros"


def registrar_cobro(
    ctx: ContextoMensaje,
    monto: Decimal,
    moneda: str | None,
    fecha: date | None,
    respuesta: str,
    concepto: str | None,
    texto: str,
    hoy: date,
    preg_id: UUID | None = None,
    texto_monto: str | None = None,
    contesta_el_aviso: bool = False,
    cobro_id: UUID | None = None,
    sin_pregunta: bool = False,
) -> bool:
    """Precarga ctx.resultado_ia con el alta si sirve; si no, arma frase y sigue por la IA."""
    alta = None
    if not sin_pregunta:
        try:
            if cobro_id is not None:
                alta = preguntas_cobro_service.alta_del_cobro(
                    ctx.db, ctx.usuario, cobro_id, respuesta, hoy
                )
            else:
                objetivo_id = preg_id
                if objetivo_id is None:
                    preg = preguntas_cobro_service.obtener_pregunta(
                        ctx.db, ctx.usuario, hoy=hoy, commit=False, solo_cobro=True
                    )
                    objetivo_id = preg.id if preg is not None else None
                if objetivo_id is not None:
                    res = preguntas_cobro_service.responder(
                        ctx.db, ctx.usuario, objetivo_id,
                        RespuestaPreguntaIn(respuesta=respuesta), hoy=hoy, commit=False,
                    )
                    alta = res.alta
        except HTTPException:
            ctx.db.rollback()
            alta = None

    sirve = (
        alta is not None
        and (moneda is None or moneda == alta.moneda)
        # Con cobro_id ya eligió el cobro; si no, "300 mil" a secas contesta por el cobro del aviso
        and (
            cobro_id is not None
            or (contesta_el_aviso and concepto is None)
            or _concepto_compatible(concepto, alta.nombre)
        )
    )
    if sirve and alta is not None:
        entidades: dict[str, Any] = {
            "tipo": "ingreso",
            "monto": float(monto),
            "moneda": moneda or alta.moneda,
            "categoria": _categoria_de_alta(ctx.db, alta.categoria_id, alta.subcategoria_id),
            "descripcion": alta.nombre,
            "fecha": fecha.isoformat() if fecha is not None else None,
            "mensaje_original": texto,
        }
        if alta.billetera_id is not None:
            cuenta = ctx.db.get(Billetera, alta.billetera_id)
            if cuenta is not None:
                nom_cta = nombre_wpp(cuenta)
                entidades["billetera_destino"] = nom_cta
                ctx.estado_previo = {"billetera_destino": nom_cta}
        ctx.resultado_ia = {
            "intent": "registrar_transaccion",
            "confianza": 1.0,
            "slot_filling": False,
            "respuesta_usuario": "",
            "entidades": entidades,
        }
        ctx.mensaje_texto = texto
        return False

    ctx.db.rollback()
    tm = texto_monto or monto_para_frase(monto, moneda)
    cola_conc = f" de {concepto.lower()}" if concepto else ""
    cola_fecha = cuando_para_frase(fecha, hoy)
    if cola_fecha and cola_fecha.strip() in normalizar_texto(tm):
        cola_fecha = ""
    lugar = lugar_dicho(texto, hoy)
    cola_lugar = f" en {lugar}" if lugar else ""
    nueva = f"cobré {tm}{cola_conc}{cola_fecha}{cola_lugar}"
    ctx.mensaje_texto = nueva
    if ctx.transcripcion is not None:
        ctx.transcripcion = nueva
    return False
