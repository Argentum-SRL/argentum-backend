# -*- coding: utf-8 -*-
"""
Plazo fijo por WhatsApp (fase_vc4d, decisiones 7A, 10A y 20A).

Cargar: "hice un plazo fijo de 500000 en galicia a 30 días al 30%" pregunta
"¿Creo el plazo fijo en Galicia de $500.000 a 30 días al 30%?" (Sí o No). Con Sí lo
crea como cuenta de inversión con monto, tasa, inicio hoy y vencimiento, y dice cuánto
va a cobrar. Hace falta dónde, cuánto y a cuántos días; sin tasa, si es tradicional en
pesos se propone la de hoy del banco ("al 18,25%, la tasa de hoy?", VE) y si no hay dato
se pide. "uva" lo carga como UVA (solo en pesos).
Al vencer: una vez cada 3 días, al final de una respuesta, el bot pregunta
"Venció tu plazo fijo de Galicia. ¿Lo renovaste o volvió a tu cuenta?". También se
puede avisar sin que pregunte ("renové el plazo fijo", "volvió el plazo fijo a mi
cuenta", "venció mi plazo fijo"). Renovar sigue con el total cobrado; volver pasa el
total a la cuenta de día a día de esa billetera (plazo_fijo_vencimiento_service).
V6: renovar sin decir la tasa usa la de hoy del banco (3A); si el plazo fijo es de una meta
y volvió a la cuenta, pregunta "¿Sigue siendo para la meta X?" (4A).
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.entidades import inferir_entidad
from app.core.jerga import PALABRAS_DOLARES
from app.core.reglas_texto_wpp import ejemplo_wpp, fecha_corta_wpp, partir_lineas_wpp
from app.models.billetera import Billetera, ModalidadPlazoFijo, TipoCuenta
from app.models.contenedor import Contenedor
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.alta_cuenta_wpp import (
    _RX_MONEDA_SUELTA,
    _guardar,
    _limpiar_donde,
    buscar_contenedor,
    nombre_billetera_nueva,
)
from app.routers.whatsapp.apartado_wpp import nombre_libre
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.routers.whatsapp.db_lookups import (
    _buscar_propuesta_pendiente,
    _buscar_slot_filling_activo,
)
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion
from app.routers.whatsapp.transferencias_texto import (
    _extraer_monto_y_moneda,
    normalizar_basico,
)
from app.services import (
    contenedores_service,
    plazo_fijo_service,
    plazo_fijo_vencimiento_service,
    rate_limit_service,
    whatsapp_service,
)
from app.services.billetera_alta_service import billetera_nueva_wpp, crear_plazo_fijo_wpp
from app.services.tasas_service import tasa_plazo_fijo
from app.utils import fecha as fecha_utils
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

logger = logging.getLogger(__name__)

INTENT_ORIGEN_PF = "alta_plazo_fijo"
INTENT_ORIGEN_VENCIDO = "plazo_fijo_vencido"
VENTANA_AVISO_SEGUNDOS = 3 * 24 * 3600

TEXTO_PF_FALTA_DATO = (
    "Mandame dónde, cuánto, a cuántos días y la tasa, así:\n"
    + ejemplo_wpp("hice un plazo fijo de 500000 en Galicia a 30 días al 30%")
    + "."
)
TEXTO_PF_NO = "Listo, no lo creo."
TEXTO_SIN_VENCIDOS = "No tenés plazos fijos vencidos."

_RX_PF = re.compile(r"\bplazo\s+fijo\b")
_RX_ALTA_PF = re.compile(
    r"^(?:che\s+)?(?:me\s+)?(?:hice|arme|arma|armame|constitui|puse|meti|abri|abrime"
    r"|cree|crea|crear|creame|cargue|carga|cargar|cargame|agrega|agregar|agregame"
    r"|tengo|hago)\b(?P<resto>.*)$"
)
_RX_DIAS = re.compile(r"\b(?:a|por|de)\s+(\d{1,3})\s*(?:dias|d)\b|\b(\d{1,3})\s*dias\b")
_RX_MESES = re.compile(r"\b(?:a|por|de)\s+(un|una|uno|dos|tres|seis|doce|\d{1,2})\s+mes(?:es)?\b")
_MESES_PALABRA = {"un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "seis": 6, "doce": 12}
_RX_TASA = re.compile(
    r"\b(?:al|a\s+una\s+tasa\s+del?|con\s+una\s+tasa\s+del?|tasa\s+del?|tasa|tna\s+del?"
    r"|tna)\s*(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:%|por\s*ciento)?(?:\s*(?:anual|tna))?"
    r"|(\d{1,3}(?:[.,]\d{1,2})?)\s*%(?:\s*(?:anual|tna))?"
)
_RX_RELLENO = re.compile(r"\b(?:un|una|el|mi|nuevo|nueva|tradicional|uva)\b")
_RX_VENCIO = re.compile(r"\bvencio\b|\bse\s+vencio\b")
_RX_RENOVE = re.compile(r"\b(?:lo\s+)?renov(?:e|o|ado|amos|aste|alo)\b")
_RX_VOLVIO = re.compile(
    r"\bvolvi(?:o|eron)\b|\bno\s+lo\s+renove\b|\blo\s+cobre\b|\bcobre\s+el\s+plazo\b"
    r"|\blo\s+saque\b|\blo\s+retire\b|\ba\s+mi\s+cuenta\b|\bme\s+lo\s+depositaron\b"
)


def _a_decimal(texto: str) -> Decimal | None:
    """Número escrito con coma o punto decimal."""
    try:
        return Decimal(texto.replace(",", "."))
    except (InvalidOperation, AttributeError):
        return None


def extraer_dias(norm: str) -> tuple[int | None, str]:
    """Días del plazo ("a 30 días" o "a 2 meses" = 60) y el texto sin esa parte."""
    m = _RX_DIAS.search(norm)
    if m:
        dias = int(m.group(1) or m.group(2))
        return dias, norm[:m.start()] + " " + norm[m.end():]
    m = _RX_MESES.search(norm)
    if m:
        cant = m.group(1)
        n = _MESES_PALABRA.get(cant) or int(cant)
        return 30 * n, norm[:m.start()] + " " + norm[m.end():]
    return None, norm


def extraer_tasa(norm: str) -> tuple[Decimal | None, str]:
    """Tasa nominal anual ("al 30%", "tna 29,5") y el texto sin esa parte."""
    m = _RX_TASA.search(norm)
    if not m:
        return None, norm
    return _a_decimal(m.group(1) or m.group(2)), norm[:m.start()] + " " + norm[m.end():]


def formato_tasa(tna: Decimal) -> str:
    """30 -> "30%"; 29.5 -> "29,5%"."""
    texto = format(Decimal(str(tna)).normalize(), "f")
    return texto.replace(".", ",") + "%"


def detectar_plazo_fijo(mensaje: str) -> dict | None:
    """
    Si el mensaje carga un plazo fijo nuevo, devuelve {"donde", "monto", "moneda",
    "dias", "tna", "uva"} (los que falten van en None). Si no es un alta, None.
    """
    norm = normalizar_basico(mensaje).strip(" .!¡")
    if not _RX_PF.search(norm) or _RX_VENCIO.search(norm):
        return None
    if _RX_RENOVE.search(norm) or _RX_VOLVIO.search(norm):
        return None
    m = _RX_ALTA_PF.match(norm)
    if not m:
        return None
    resto = m.group("resto")
    uva = bool(re.search(r"\buva\b", resto))
    dias, resto = extraer_dias(resto)
    tna, resto = extraer_tasa(resto)
    resto = _RX_RELLENO.sub(" ", _RX_PF.sub(" ", resto))
    monto, moneda, resto = _extraer_monto_y_moneda(resto)
    m_mon = _RX_MONEDA_SUELTA.search(resto)
    if m_mon:
        if moneda is None:
            moneda = "USD" if m_mon.group(1) in PALABRAS_DOLARES else "ARS"
        resto = resto[:m_mon.start()] + " " + resto[m_mon.end():]
    partes = re.split(r"\ben\b", resto, maxsplit=1)
    donde = _limpiar_donde(partes[1] if len(partes) > 1 else partes[0])
    return {
        "donde": donde or None,
        "monto": monto,
        "moneda": moneda or "ARS",
        "dias": dias,
        "tna": tna,
        "uva": uva,
    }


def manejar_alta_plazo_fijo(ctx: ContextoMensaje) -> bool:
    """Plazo fijo nuevo: pregunta Sí o No, o explica qué falta."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    pedido = detectar_plazo_fijo(ctx.mensaje_texto)
    if pedido is None:
        return False
    if not pedido["donde"] or pedido["monto"] is None or not pedido["dias"]:
        _guardar(ctx, TEXTO_PF_FALTA_DATO, None, "alta_plazo_fijo")
        return True

    db = ctx.db
    mon_enum = Moneda.USD if pedido["moneda"] == "USD" else Moneda.ARS
    modalidad = ModalidadPlazoFijo.UVA if pedido["uva"] else ModalidadPlazoFijo.TRADICIONAL
    hoy = fecha_utils.hoy_argentina()
    vence = hoy + timedelta(days=pedido["dias"])
    cont = buscar_contenedor(db, ctx.usuario.id, pedido["donde"])
    if cont is not None:
        nombre_bill, entidad = cont.nombre, cont.entidad_id
    else:
        nombre_bill, entidad = nombre_billetera_nueva(pedido["donde"])
    tasa_de_hoy = False
    if pedido["tna"] is None:
        # VE: sin tasa, se propone la de hoy del banco (solo tradicional en pesos)
        sugerida = None
        if mon_enum == Moneda.ARS and not pedido["uva"]:
            sugerida = tasa_plazo_fijo(db, entidad or inferir_entidad(nombre_bill), hoy)
        if sugerida is None:
            _guardar(ctx, TEXTO_PF_FALTA_DATO, None, "alta_plazo_fijo")
            return True
        pedido["tna"] = sugerida.tna.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        tasa_de_hoy = True
    try:
        if cont is not None:
            contenedores_service.validar_tipo_cuenta(
                TipoCuenta.INVERSION, bool(cont.es_efectivo)
            )
        plazo_fijo_service.validar_plazo_fijo(
            TipoCuenta.INVERSION, mon_enum, pedido["monto"], pedido["tna"],
            hoy, vence, modalidad,
        )
    except HTTPException as exc:
        _guardar(ctx, str(exc.detail), None, "alta_plazo_fijo")
        return True
    estado = {
        "intent_origen": INTENT_ORIGEN_PF,
        "monto": float(pedido["monto"]),
        "moneda": pedido["moneda"],
        "tna": str(pedido["tna"]),
        "vencimiento": vence.isoformat(),
        "modalidad": modalidad.value,
        "contenedor_id": str(cont.id) if cont is not None else None,
        "nombre_billetera": nombre_bill,
        "entidad_id": entidad,
        "datos_faltantes": ["confirmar_plazo_fijo"],
    }
    monto_fmt = formatear_monto(float(pedido["monto"]), mon_enum, con_decimales=False)
    uva = " UVA" if pedido["uva"] else ""
    texto = (
        f"¿Creo el plazo fijo{uva} en {nombre_bill} de {monto_fmt} "
        f"a {pedido['dias']} días al {formato_tasa(pedido['tna'])}"
        + (", la tasa de hoy?" if tasa_de_hoy else "?")
    )
    _guardar(ctx, texto, estado, "alta_plazo_fijo")
    return True


def _pendiente(db: Session, usuario_id: Any, intent: str) -> ConversacionWpp | None:
    """La pregunta abierta de este tipo, si hay."""
    conv = _buscar_slot_filling_activo(usuario_id, db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return None
    if conv.slot_filling_estado.get("intent_origen") != intent:
        return None
    return conv


def _texto_cobro(db: Session, pf: Billetera, hoy: date) -> str | None:
    """'Vas a cobrar $X el 19/12.' (o 'unos $X' si es UVA), o None si no hay dato."""
    res = plazo_fijo_service.cobro_de_cuenta(db, pf, hoy)
    if res is None:
        return None
    total = formatear_monto(float(res.total), pf.moneda, con_decimales=False)
    unos = "unos " if res.estimado else ""
    return f"Vas a cobrar {unos}{total} el {fecha_corta_wpp(pf.pf_fecha_vencimiento, hoy)}."


def manejar_respuesta_plazo_fijo(ctx: ContextoMensaje) -> bool:
    """Sí: crea el plazo fijo. No: no lo crea. Otra cosa: sigue su camino."""
    if not ctx.usuario:
        return False
    db = ctx.db
    conv = _pendiente(db, ctx.usuario.id, INTENT_ORIGEN_PF)
    if conv is None:
        return False
    estado = dict(conv.slot_filling_estado)
    conv.slot_filling_activo = False
    texto = (ctx.mensaje_texto or "").strip()
    if _es_cancelacion(texto):
        conv.accion_ejecutada = "cancelada"
        _guardar(ctx, TEXTO_PF_NO, None, "alta_plazo_fijo")
        return True
    if not (_es_confirmacion(texto) or texto == "1"):
        db.commit()
        return False

    mon_enum = Moneda.USD if estado.get("moneda") == "USD" else Moneda.ARS
    cont_id = estado.get("contenedor_id")
    if cont_id:
        cont = db.get(Contenedor, UUID(str(cont_id)))
    else:
        cont = billetera_nueva_wpp(
            db, ctx.usuario.id, estado["nombre_billetera"], estado.get("entidad_id")
        )
    pf = crear_plazo_fijo_wpp(
        db,
        ctx.usuario.id,
        cont,
        nombre_libre(db, cont.id, "Plazo fijo"),
        mon_enum,
        Decimal(str(estado["monto"])),
        Decimal(str(estado["tna"])),
        date.fromisoformat(estado["vencimiento"]),
        ModalidadPlazoFijo(estado.get("modalidad") or "tradicional"),
        commit=False,
    )
    db.expire(cont, ["cuentas"])
    conv.accion_ejecutada = "plazo_fijo_creado"
    monto_fmt = formatear_monto(float(estado["monto"]), mon_enum, con_decimales=False)
    hecho = f"Listo. Creé {nombre_wpp(pf)} con {monto_fmt}."
    cobro = _texto_cobro(db, pf, fecha_utils.hoy_argentina())
    if cobro:
        hecho = f"{hecho}\n{cobro}"
    _guardar(ctx, partir_lineas_wpp(hecho), None, "alta_plazo_fijo")
    return True


# ---------------------------------------------------------------------------
# Plazo fijo vencido: renovar o volver a la cuenta
# ---------------------------------------------------------------------------


def _elegir_vencido(
    db: Session, usuario_id: Any, norm: str, hoy: date
) -> Billetera | None:
    """El plazo fijo vencido que nombra el mensaje (por su billetera) o el más viejo."""
    vencidos = plazo_fijo_service.plazos_fijos_vencidos(db, usuario_id, hoy)
    if not vencidos:
        return None
    for pf in vencidos:
        cont = db.get(Contenedor, pf.contenedor_id) if pf.contenedor_id else None
        if cont is not None and re.search(
            rf"\b{re.escape(normalizar_texto(cont.nombre))}\b", norm
        ):
            return pf
    return vencidos[0]


def _que_hizo(norm: str) -> str | None:
    """'renovar', 'volver' o None."""
    if norm in ("2",) or _RX_VOLVIO.search(norm):
        return "volver"
    if norm in ("1",) or _RX_RENOVE.search(norm):
        return "renovar"
    return None


def _ejecutar(
    ctx: ContextoMensaje,
    pf: Billetera,
    accion: str,
    norm: str,
    sigue_para_meta: bool | None = None,
    monto: Decimal | None = None,
) -> None:
    """
    Renueva o pasa a la cuenta y responde. V6 (3A): sin tasa, renovar toma la de hoy del
    banco y la dice. V6 (4A): si el plazo fijo es de una meta y volvió a la cuenta, primero
    pregunta "¿Sigue siendo para la meta X?" (Sí o No).
    """
    db = ctx.db
    uid = ctx.usuario.id
    hoy = fecha_utils.hoy_argentina()
    if accion == "renovar":
        dias, resto = extraer_dias(norm)
        tna, _ = extraer_tasa(resto)
        try:
            plazo_fijo_vencimiento_service.renovar(
                db, uid, pf, hoy, dias=dias, tna=tna, commit=False
            )
        except ValueError as e:
            db.rollback()
            _guardar(ctx, str(e), None, "plazo_fijo_vencido")
            return
        total = formatear_monto(float(pf.pf_monto), pf.moneda, con_decimales=False)
        vence = fecha_corta_wpp(pf.pf_fecha_vencimiento, hoy) or "hoy"
        tasa = f" al {formato_tasa(pf.tna)}" if pf.tna is not None else ""
        texto = f"Listo. Lo renové con {total}{tasa} hasta el {vence}."
    else:
        if monto is None:
            monto, _, _ = _extraer_monto_y_moneda(norm)
        meta = plazo_fijo_vencimiento_service.meta_del_plazo_fijo(db, pf)
        if meta is not None and sigue_para_meta is None:
            estado = {
                "intent_origen": INTENT_ORIGEN_VENCIDO,
                "billetera_id": str(pf.id),
                "datos_faltantes": ["plazo_fijo_meta"],
                "monto": str(monto) if monto is not None else None,
            }
            pregunta = f"¿Sigue siendo para la meta {meta.nombre}?\n1. Sí\n2. No"
            _guardar(ctx, pregunta, estado, "plazo_fijo_vencido")
            return
        destino, pasado = plazo_fijo_vencimiento_service.pasar_a_cuenta(
            db, uid, pf, hoy, total=monto, commit=False, sigue_para_meta=sigue_para_meta
        )
        total = formatear_monto(float(pasado), pf.moneda, con_decimales=False)
        texto = f"Listo. Pasé {total} a {nombre_wpp(destino)}."
        if meta is not None and sigue_para_meta:
            texto = f"Listo. Pasé {total} a {nombre_wpp(destino)}, para tu meta {meta.nombre}."
    _guardar(ctx, texto, None, "plazo_fijo_vencido")


def manejar_plazo_fijo_vencido(ctx: ContextoMensaje) -> bool:
    """
    Mensaje sobre un plazo fijo vencido ("renové el plazo fijo", "venció mi plazo
    fijo"...): renueva, pasa a la cuenta o pregunta qué pasó.
    """
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    norm = normalizar_basico(ctx.mensaje_texto).strip(" .!¡?¿")
    if not _RX_PF.search(norm):
        return False
    accion = _que_hizo(norm)
    if accion is None and not _RX_VENCIO.search(norm):
        return False
    db = ctx.db
    pf = _elegir_vencido(db, ctx.usuario.id, norm, fecha_utils.hoy_argentina())
    if pf is None:
        _guardar(ctx, TEXTO_SIN_VENCIDOS, None, "plazo_fijo_vencido")
        return True
    if accion is not None:
        _ejecutar(ctx, pf, accion, norm)
        return True
    estado = {
        "intent_origen": INTENT_ORIGEN_VENCIDO,
        "billetera_id": str(pf.id),
        "datos_faltantes": ["plazo_fijo_vencido"],
    }
    texto = (
        f"Venció {nombre_wpp(pf)}. ¿Lo renovaste o volvió a tu cuenta?\n"
        "1. Lo renové\n2. Volvió a mi cuenta"
    )
    _guardar(ctx, texto, estado, "plazo_fijo_vencido")
    return True


def manejar_respuesta_vencido(ctx: ContextoMensaje) -> bool:
    """
    Respuesta a '¿Lo renovaste o volvió a tu cuenta?' (de la pregunta o del aviso) y, si el
    plazo fijo es de una meta, a '¿Sigue siendo para la meta X?' (V6, 4A).
    """
    if not ctx.usuario:
        return False
    db = ctx.db
    conv = _pendiente(db, ctx.usuario.id, INTENT_ORIGEN_VENCIDO)
    if conv is None:
        return False
    conv.slot_filling_activo = False
    estado = conv.slot_filling_estado
    norm = normalizar_basico(ctx.mensaje_texto or "").strip(" .!¡?¿")
    pf_id = estado.get("billetera_id")
    pf = db.get(Billetera, UUID(str(pf_id))) if pf_id else None
    hoy = fecha_utils.hoy_argentina()
    if "plazo_fijo_meta" in (estado.get("datos_faltantes") or []):
        sigue = _sigue_para_meta(norm)
        if sigue is None or pf is None or not plazo_fijo_service.plazo_fijo_vencido(pf, hoy):
            db.commit()
            return False
        conv.accion_ejecutada = "plazo_fijo_volver"
        monto = Decimal(estado["monto"]) if estado.get("monto") else None
        _ejecutar(ctx, pf, "volver", norm, sigue_para_meta=sigue, monto=monto)
        return True
    accion = _que_hizo(norm)
    if accion is None or pf is None or not plazo_fijo_service.plazo_fijo_vencido(pf, hoy):
        db.commit()
        return False
    conv.accion_ejecutada = f"plazo_fijo_{accion}"
    _ejecutar(ctx, pf, accion, norm)
    return True


def _sigue_para_meta(norm: str) -> bool | None:
    """'1', sí → True; '2', no → False; otra cosa → None."""
    if norm == "1" or _es_confirmacion(norm):
        return True
    if norm == "2" or norm in ("no", "nop", "no es", "ya no") or norm.startswith("no "):
        return False
    return None


def agregar_aviso_plazo_fijo(db: Session, usuario: Usuario) -> bool:
    """
    Suma al final de la respuesta, como mucho una vez cada 3 días por plazo fijo,
    "Venció tu plazo fijo de Galicia. ¿Lo renovaste o volvió a tu cuenta?" y deja la
    pregunta abierta para la próxima respuesta.
    """
    try:
        buzon = whatsapp_service.buzon_actual()
        if usuario is None or buzon is None or buzon.tiene_aviso():
            return False
        uid = usuario.id
        if _buscar_propuesta_pendiente(uid, db) or _buscar_slot_filling_activo(uid, db):
            return False
        vencidos = plazo_fijo_service.plazos_fijos_vencidos(
            db, uid, fecha_utils.hoy_argentina()
        )
        for pf in vencidos:
            cont = db.get(Contenedor, pf.contenedor_id) if pf.contenedor_id else None
            donde = cont.nombre if cont is not None else pf.nombre
            texto = f"Venció tu plazo fijo de {donde}. ¿Lo renovaste o volvió a tu cuenta?"
            if len(texto) > 90:
                continue
            if not rate_limit_service.avisar_una_vez(
                "aviso_plazo_fijo_wpp", str(pf.id), VENTANA_AVISO_SEGUNDOS
            ):
                continue
            estado = {
                "intent_origen": INTENT_ORIGEN_VENCIDO,
                "billetera_id": str(pf.id),
                "datos_faltantes": ["plazo_fijo_vencido"],
            }

            def al_enviar(texto=texto, estado=estado):
                from app.core.database import SessionLocal

                with SessionLocal() as s:
                    s.add(
                        ConversacionWpp(
                            usuario_id=uid,
                            wamid=None,
                            mensaje_usuario="",
                            tipo_mensaje=TipoMensajeWpp.TEXTO,
                            transcripcion=None,
                            mensaje_bot=texto,
                            intent_detectado="plazo_fijo_vencido",
                            entidades=estado,
                            accion_ejecutada=None,
                            confianza=Decimal("1.000"),
                            slot_filling_activo=True,
                            slot_filling_estado=estado,
                        )
                    )
                    s.commit()

            return buzon.agregar_aviso(texto, "plazo_fijo_vencido", al_enviar=al_enviar)
        return False
    except Exception as exc:
        db.rollback()
        logger.error("Error al agregar el aviso de plazo fijo vencido: %s", exc, exc_info=True)
        return False
