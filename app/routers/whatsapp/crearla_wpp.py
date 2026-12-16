# -*- coding: utf-8 -*-
"""
"1. Crearla / 2. Era otra de tus cuentas" para gastos e ingresos (fase_vc4c, decisión 5A).

Si el mensaje nombra una billetera que no tiene cuenta de día a día en la moneda del
movimiento ("cobré 100 dólares en mercado pago" y Mercado Pago solo tiene pesos), o una
entidad conocida que la persona no cargó ("gasté 5000 con brubank"), el bot pregunta:
  Mercado Pago no tiene cuenta en dólares.      /   No tenés Brubank cargada.
  1. Crearla                                     /   1. Crearla
  2. Era otra de tus cuentas                     /   2. Era otra de tus cuentas
Si no hay ninguna cuenta en esa moneda, la pregunta es "¿La creo?" (Sí o No).
Crearla hace una cuenta de día a día sin saldo (como el pase de M1) y anota ahí el
movimiento; Era otra muestra el menú de cuentas de esa moneda.
El gasto en dólares desde una billetera que solo tiene pesos sigue con "¿Cuántos pesos
te cobraron?" (fase_f2a): ese caso no llega acá.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

from app.core.entidades import ENTIDADES, entidad_de_texto
from app.core.reglas_texto_wpp import partir_lineas_wpp
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.usuario import Moneda
from app.routers.whatsapp.alta_cuenta_wpp import (
    buscar_contenedor,
    contenedores_activos,
    nombre_cuenta_moneda,
)
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.db_lookups import (
    _buscar_slot_filling_activo,
    _obtener_billeteras_activas,
)
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion
from app.routers.whatsapp.resolvers_cascada import (
    _generar_menu_billeteras,
    ids_opciones_menu,
    resolver_billetera_cascada,
)
from app.services import cuentas_service, whatsapp_service
from app.services.billetera_alta_service import crear_cuenta_wpp
from app.utils.texto import normalizar_texto

INTENT_ORIGEN_CREARLA = "crearla_cuenta"
OPCIONES_CREARLA = "1. Crearla\n2. Era otra de tus cuentas"
_PALABRAS_CREAR = {"crearla", "creala", "crear", "crea", "crearlo", "crealo"}
_PALABRAS_OTRA = {"era otra", "otra", "era otra de tus cuentas", "otra cuenta", "era otra cuenta"}


def _que_crear(
    ctx: ContextoMensaje,
    raw: str,
    billeteras_todas: list,
    moneda: str,
) -> tuple[dict, str] | None:
    """Qué cuenta se ofrece crear y el primer renglón de la pregunta, o None."""
    db = ctx.db
    uid = ctx.usuario.id
    mon_enum = Moneda.USD if moneda == "USD" else Moneda.ARS
    nom_mon = "dólares" if moneda == "USD" else "pesos"
    cont = buscar_contenedor(db, uid, raw)
    if cont is not None:
        if cuentas_service.cuenta_para_movimiento(db, uid, cont.id, mon_enum) is not None:
            return None
        crear = {
            "contenedor_id": str(cont.id),
            "nombre": nombre_cuenta_moneda(moneda),
            "entidad_id": cont.entidad_id,
            "es_efectivo": bool(cont.es_efectivo),
        }
        return crear, f"{cont.nombre} no tiene cuenta en {nom_mon}."

    ent = entidad_de_texto(raw)
    if not ent or ent not in ENTIDADES:
        return None
    if any(c.entidad_id == ent for c in contenedores_activos(db, uid)):
        return None
    b_otra, cands = resolver_billetera_cascada(raw, billeteras_todas)
    if b_otra is not None or cands:
        return None
    nombre = ENTIDADES[ent]["nombre"]
    crear = {
        "contenedor_id": None,
        "nombre": nombre,
        "entidad_id": ent,
        "es_efectivo": False,
    }
    return crear, f"No tenés {nombre} cargada."


def preguntar_crearla(
    ctx: ContextoMensaje,
    entidades: dict,
    clave_bill: str,
    clave_otra: str,
    billeteras_todas: list,
    billeteras_moneda: list,
    tipo_act: str,
) -> bool:
    """
    Si corresponde la pregunta de 5A, la deja armada en ctx.resultado_ia (se guarda
    como pregunta pendiente al despachar) y devuelve True.
    """
    raw = entidades.get(clave_bill) or entidades.get("billetera") or entidades.get(clave_otra)
    if not raw or entidades.get("monto") is None:
        return False
    b_match, cands = resolver_billetera_cascada(str(raw), billeteras_moneda)
    if b_match is not None or cands:
        return False
    moneda = "USD" if entidades.get("moneda") == "USD" else "ARS"
    armado = _que_crear(ctx, str(raw), billeteras_todas, moneda)
    if armado is None:
        return False
    crear, renglon = armado
    con_opciones = bool(billeteras_moneda)
    crear.update({"con_opciones": con_opciones, "clave_bill": clave_bill, "tipo": tipo_act})
    texto = (
        f"{renglon}\n{OPCIONES_CREARLA}" if con_opciones else f"{renglon} ¿La creo?"
    )
    resultado_ia = ctx.resultado_ia
    entidades["intent_origen"] = INTENT_ORIGEN_CREARLA
    entidades["crearla"] = crear
    entidades["datos_faltantes"] = ["crearla_cuenta"]
    entidades["moneda"] = moneda
    entidades[clave_bill] = None
    resultado_ia["intent"] = "slot_filling"
    resultado_ia["slot_filling"] = True
    resultado_ia["datos_faltantes"] = ["crearla_cuenta"]
    resultado_ia["respuesta_usuario"] = partir_lineas_wpp(texto)
    return True


def _buscar_pendiente(ctx: ContextoMensaje) -> ConversacionWpp | None:
    """La pregunta de 5A que sigue abierta, si hay."""
    conv = _buscar_slot_filling_activo(ctx.usuario.id, ctx.db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return None
    if conv.slot_filling_estado.get("intent_origen") != INTENT_ORIGEN_CREARLA:
        return None
    return conv


def _responder(ctx: ContextoMensaje, texto: str, estado: dict | None) -> None:
    """Guarda el ida y vuelta (con pregunta pendiente si hay estado) y responde."""
    ctx.db.add(
        ConversacionWpp(
            usuario_id=ctx.usuario.id,
            wamid=ctx.wamid,
            mensaje_usuario=ctx.mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=texto,
            intent_detectado="slot_filling" if estado else "cancelar",
            entidades=estado or {},
            accion_ejecutada=None,
            confianza=Decimal("1.000"),
            slot_filling_activo=estado is not None,
            slot_filling_estado=estado,
        )
    )
    ctx.db.commit()
    whatsapp_service.enviar_whatsapp(ctx.from_number, texto)


def manejar_respuesta_crearla(ctx: ContextoMensaje) -> bool:
    """Respuesta a la pregunta de 5A: crea la cuenta y anota, o muestra el menú."""
    if not ctx.usuario:
        return False
    conv = _buscar_pendiente(ctx)
    if conv is None:
        return False
    estado = dict(conv.slot_filling_estado)
    crear = dict(estado.get("crearla") or {})
    con_opciones = bool(crear.get("con_opciones"))
    texto = (ctx.mensaje_texto or "").strip()
    norm = normalizar_texto(texto).strip(" .!¡")

    if _es_cancelacion(texto):
        conv.slot_filling_activo = False
        conv.accion_ejecutada = "cancelada"
        _responder(ctx, "Listo, no lo anoto.", None)
        return True
    if con_opciones and norm.isdigit() and norm not in ("1", "2"):
        whatsapp_service.enviar_whatsapp(
            ctx.from_number, "Ese número no está en la lista. Elegí del 1 al 2."
        )
        return True
    elegir_crear = norm == "1" if con_opciones else (norm == "1" or _es_confirmacion(texto))
    elegir_crear = elegir_crear or norm in _PALABRAS_CREAR
    elegir_otra = con_opciones and (norm == "2" or norm in _PALABRAS_OTRA)
    if not (elegir_crear or elegir_otra):
        conv.slot_filling_activo = False
        ctx.db.commit()
        return False

    clave_bill = crear.get("clave_bill") or "billetera_origen"
    tipo = crear.get("tipo") or "egreso"
    mon_enum = Moneda.USD if estado.get("moneda") == "USD" else Moneda.ARS
    # Sin la billetera nombrada: la cuenta sale del menú o es la recién creada
    sacar = ("intent_origen", "crearla", "billetera")
    base = {k: v for k, v in estado.items() if k not in sacar}

    if elegir_otra:
        conv.slot_filling_activo = False
        bills = _obtener_billeteras_activas(ctx.usuario.id, ctx.db, moneda=mon_enum)
        nuevo = {
            **base,
            "datos_faltantes": [clave_bill],
            "opciones_menu_ids": ids_opciones_menu(bills),
        }
        _responder(ctx, _generar_menu_billeteras(bills, tipo=tipo), nuevo)
        return True

    cuenta = crear_cuenta_wpp(
        ctx.db,
        ctx.usuario.id,
        crear["nombre"],
        mon_enum,
        crear.get("entidad_id"),
        contenedor_id=_uuid(crear.get("contenedor_id")),
        es_efectivo=bool(crear.get("es_efectivo")),
        commit=False,
    )
    nuevo = {**base, "datos_faltantes": [clave_bill], "opciones_menu_ids": [str(cuenta.id)]}
    conv.slot_filling_estado = nuevo
    ctx.db.flush()
    from app.routers.whatsapp.handlers_menus import manejar_menu_billetera

    return manejar_menu_billetera(
        "1",
        ctx.usuario,
        ctx.db,
        ctx.from_number,
        wamid=ctx.wamid,
        conv_activa=conv,
        estado_previo=nuevo,
    )


def _uuid(valor: Any) -> UUID | None:
    """Convierte el id guardado como texto en UUID (o None)."""
    return UUID(str(valor)) if valor else None


# ---------------------------------------------------------------------------
# 5A dentro de un lote: varios movimientos en un mensaje (fase_vc4d)
# ---------------------------------------------------------------------------


def que_crear_en_lote(
    ctx: ContextoMensaje, op: dict, billeteras_todas: list, billeteras_moneda: list
) -> dict | None:
    """
    Si un movimiento del lote nombra una billetera sin cuenta de día a día en esa moneda
    (o una entidad sin cargar), qué cuenta se ofrece crear; si no, None. El gasto en
    dólares desde una billetera con pesos no entra (sigue como hasta ahora).
    """
    raw = op.get("billetera")
    if not raw or op.get("monto") is None:
        return None
    moneda = "USD" if op.get("moneda") == "USD" else "ARS"
    tipo = op.get("tipo") or "egreso"
    if moneda == "USD" and tipo == "egreso":
        cont = buscar_contenedor(ctx.db, ctx.usuario.id, str(raw))
        if cont is not None and cuentas_service.cuenta_para_movimiento(
            ctx.db, ctx.usuario.id, cont.id, Moneda.ARS
        ) is not None:
            return None
    armado = _que_crear(ctx, str(raw), billeteras_todas, moneda)
    if armado is None:
        return None
    crear, renglon = armado
    crear.update(
        {
            "con_opciones": bool(billeteras_moneda),
            "clave_bill": "billetera_lote",
            "tipo": tipo,
            "renglon": renglon,
        }
    )
    return crear


def preguntar_crearla_lote(
    ctx: ContextoMensaje,
    entidades: dict,
    operaciones: list,
    crear_lote: list,
) -> bool:
    """
    Arma la pregunta de 5A para el primer movimiento del lote que la necesita; con
    Crearla o Era otra sigue el lote como la pregunta de cuenta de siempre.
    """
    if not crear_lote:
        return False
    op, crear = crear_lote[0]
    renglon = crear.pop("renglon")
    texto = (
        f"{renglon}\n{OPCIONES_CREARLA}"
        if crear["con_opciones"]
        else f"{renglon} ¿La creo?"
    )
    entidades["tipo_flujo"] = "lote_slot_filling"
    entidades["operaciones"] = operaciones
    entidades["ops_pendientes_ids"] = [op["id"]]
    entidades["moneda"] = "USD" if op.get("moneda") == "USD" else "ARS"
    entidades["tipo"] = crear["tipo"]
    entidades["intent_origen"] = INTENT_ORIGEN_CREARLA
    entidades["crearla"] = crear
    entidades["datos_faltantes"] = ["crearla_cuenta"]
    resultado_ia = ctx.resultado_ia
    resultado_ia["intent"] = "slot_filling"
    resultado_ia["slot_filling"] = True
    resultado_ia["datos_faltantes"] = ["crearla_cuenta"]
    resultado_ia["respuesta_usuario"] = partir_lineas_wpp(texto)
    return True
