"""
Varios gastos en un mensaje pagados con tarjeta (D7 de REGLAS_TEXTOS_WHATSAPP.md).

Con un solo gasto, si la tarjeta nombrada puede ser más de una se pregunta cuál fue. En una lista
pasa lo mismo: nunca se anotan desde una cuenta por no saber qué tarjeta es. Al contestar, la
lista se arma de nuevo desde el principio con la tarjeta elegida, así que lo demás (cuentas sin
nombrar, cuentas por crear, repetidos) sigue el camino de siempre.
"""
from __future__ import annotations

from decimal import Decimal
import re

from sqlalchemy.orm import Session

from app.core.reglas_texto_wpp import nombre_tarjeta_wpp
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.tarjeta_credito import TarjetaCredito
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.parsers import _nombre_corto_categoria
from app.routers.whatsapp.propuestas import _resolver_mencion_tarjeta_en_texto
from app.routers.whatsapp.resolvers_cascada import (
    FORMAS_GENERICAS_TARJETA,
    _generar_menu_tarjetas,
    ids_opciones_menu,
    resolver_tarjeta_cascada,
)
from app.services import whatsapp_service
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

TIPO_FLUJO = "lote_tarjeta"
_RX_DEBITO = re.compile(r"\b(?:(?:visa|mastercard|master|cabal|tarjeta)\s+)*(?:de\s+)?debito\b")


def tarjetas_por_movimiento(
    operaciones: list[dict],
    mensaje: str,
    tarjetas: list[TarjetaCredito],
    es_foto: bool = False,
    elegidas: dict | None = None,
) -> dict[int, list[TarjetaCredito]]:
    """
    Con qué tarjetas se pudo pagar cada movimiento de la lista: ninguna si no fue con tarjeta,
    una si está claro y varias si hay que preguntar. `elegidas` trae lo que la persona ya contestó.
    """
    posibles = {}
    por_id = {str(t.id): t for t in tarjetas}
    nombradas = [] if es_foto else tarjetas_nombradas(mensaje, tarjetas)
    # Si la IA no separó con qué se pagó cada uno, la tarjeta vale para los que no nombran cuenta
    sin_separar = not any(op.get("tarjeta") for op in operaciones)
    hay_debito = "debito" in normalizar_texto(mensaje)
    for op in operaciones:
        ya = por_id.get(str((elegidas or {}).get(str(op["id"]))))
        dicha = str(op.get("tarjeta") or "")
        una, varias = resolver_tarjeta_cascada(dicha, tarjetas)
        if ya:
            posibles[op["id"]] = [ya]
        elif es_foto:
            posibles[op["id"]] = [una] if una else []
        elif (op.get("tipo") or "egreso") != "egreso":
            posibles[op["id"]] = []
        elif dicha:
            ids = {t.id for t in ([una] if una else varias)}
            posibles[op["id"]] = [t for t in nombradas if t.id in ids] or nombradas
        elif sin_separar and not op.get("billetera") and not hay_debito:
            posibles[op["id"]] = nombradas
        else:
            posibles[op["id"]] = []
    return posibles


def tarjetas_nombradas(mensaje: str, tarjetas: list[TarjetaCredito]) -> list[TarjetaCredito]:
    """Las tarjetas de crédito que pueden ser las del mensaje; todas si solo dice "con tarjeta"."""
    m_norm = normalizar_texto(mensaje)
    if not tarjetas or "debito automatico" in m_norm:
        return []
    m_norm = _RX_DEBITO.sub(" ", m_norm)
    _, nombradas = _resolver_mencion_tarjeta_en_texto(m_norm, tarjetas)
    if nombradas:
        return nombradas
    return tarjetas if any(normalizar_texto(g) in m_norm for g in FORMAS_GENERICAS_TARJETA) else []


def usar_tarjeta(op: dict, tarjeta: TarjetaCredito) -> None:
    """Deja el movimiento pagado con esa tarjeta."""
    op["tarjeta_id"] = str(tarjeta.id)
    op["tarjeta"] = nombre_tarjeta_wpp(tarjeta) or tarjeta.nombre
    op["billetera"] = None
    op["resuelta"] = True


def _pregunta(op: dict, pendientes: int, total: int) -> str:
    """Una pregunta para todos si falta en todos; si no, la del gasto que falta."""
    if pendientes == total:
        return "¿Con qué tarjeta fueron los gastos?"
    if op.get("monto") is None:
        return "¿Con qué tarjeta fue?"
    moneda = Moneda.USD if op.get("moneda") == "USD" else Moneda.ARS
    monto = formatear_monto(op["monto"], moneda, con_decimales=False)
    return f"¿Con qué tarjeta fueron los {monto} de {_nombre_corto_categoria(op.get('categoria'))}?"


def preguntar_tarjeta(
    ctx: ContextoMensaje,
    entidades: dict,
    operaciones: list[dict],
    dudosas: list[tuple[dict, list[TarjetaCredito]]],
) -> bool:
    """Pregunta la tarjeta de los movimientos que pueden ser con más de una. False si no hay."""
    if not dudosas:
        return False
    op, opciones = dudosas[0]
    ids = ids_opciones_menu(opciones)
    juntas = [o["id"] for o, posibles in dudosas if ids_opciones_menu(posibles) == ids]
    entidades["tipo_flujo"] = TIPO_FLUJO
    entidades["datos_faltantes"] = ["tarjeta_lote"]
    entidades["ops_tarjeta_ids"] = juntas
    entidades["opciones_menu_ids"] = ids
    entidades.setdefault("mensaje_original", ctx.mensaje_texto)
    res = ctx.resultado_ia
    res["intent"] = "slot_filling"
    res["slot_filling"] = True
    res["datos_faltantes"] = ["tarjeta_lote"]
    res["respuesta_usuario"] = _generar_menu_tarjetas(
        opciones, encabezado=_pregunta(op, len(juntas), len(operaciones))
    )
    return True


def continuar(
    tarjeta: TarjetaCredito,
    mensaje: str,
    usuario: Usuario,
    db: Session,
    from_number: str,
    wamid: str | None,
    conv_activa: ConversacionWpp,
) -> bool:
    """Con la tarjeta elegida, vuelve a armar la lista y manda lo que sigue."""
    from app.routers.whatsapp.etapa_resolucion import procesar_resolucion_billetera_y_propuestas

    entidades = dict(conv_activa.slot_filling_estado or {})
    elegidas = dict(entidades.get("tarjetas_lote") or {})
    elegidas.update({str(i): str(tarjeta.id) for i in entidades.pop("ops_tarjeta_ids", [])})
    entidades["tarjetas_lote"] = elegidas
    for clave in ("tipo_flujo", "datos_faltantes", "opciones_menu_ids"):
        entidades.pop(clave, None)
    ctx = ContextoMensaje(
        datos_mensaje={}, msg={}, wamid=wamid, from_number=from_number, msg_type="text", t_inicio=0.0,
        db=db, usuario=usuario, mensaje_texto=str(entidades.get("mensaje_original") or ""),
        resultado_ia={"intent": "registrar_transaccion", "entidades": entidades},
    )
    if entidades.get("confianza_baja"):
        ctx.confianza_ia_raw = 0.0
    procesar_resolucion_billetera_y_propuestas(ctx)
    res = ctx.resultado_ia
    falta_algo = bool(res.get("slot_filling"))
    conv_activa.slot_filling_activo = False
    db.add(ConversacionWpp(
        usuario_id=usuario.id, wamid=wamid, mensaje_usuario=mensaje, tipo_mensaje=TipoMensajeWpp.TEXTO,
        transcripcion=None, mensaje_bot=res["respuesta_usuario"], intent_detectado=res["intent"],
        entidades=res["entidades"], accion_ejecutada=None, confianza=Decimal("1.000"),
        slot_filling_activo=falta_algo, slot_filling_estado=res["entidades"] if falta_algo else None,
    ))
    db.commit()
    whatsapp_service.enviar_whatsapp(from_number, res["respuesta_usuario"])
    return True
