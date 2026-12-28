"""
Cambiar con qué se pagó una compra con tarjeta que todavía no se confirmó: "no, fue con la amex"
cambia la tarjeta, "eran 6 cuotas" cambia las cuotas y "no, fue con efectivo" la pasa a esa cuenta.
Sin IA.
"""
from __future__ import annotations

from decimal import Decimal
import re
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.conversacion_wpp import ConversacionWpp
from app.models.tarjeta_credito import TarjetaCredito
from app.models.usuario import Usuario
from app.routers.whatsapp import cuotas_sin_tarjeta_wpp, respuesta_tarjeta_wpp
from app.routers.whatsapp.cuotas_texto_wpp import CuotasDichas, cuotas_dichas
from app.routers.whatsapp.db_lookups import _obtener_tarjetas_activas
from app.routers.whatsapp.parsers import _parsear_fecha_texto
from app.routers.whatsapp.regla_registro import montos_del_texto
from app.routers.whatsapp.resolvers_cascada import _generar_menu_tarjetas, ids_opciones_menu
from app.services import whatsapp_service
from app.utils.texto import normalizar_texto

_RX_CORRIGE = re.compile(
    r"^(?:(?:ya\s+)?no|nono|nop|na|esa|fue|fueron|era|eran|es|son|con|a|en|la|mejor|perdon|disculpa|uy|uh|che|mal|pero|si|sip|sii+|dale|"
    r"ok|okey|bueno|listo|sin|me\s+equivoque|cambi\w*|pone\w*|pasa\w*|corregi\w*|usa\w*|"
    r"visa|master\w*|amex|american|cabal|tarjeta)\b"
    r"|^\d{1,2}\s*(?:cuotas?|pagos?)\b"
    r"|^(?:seis|tres|doce|dos|nueve|cuatro|cinco)\s+(?:cuotas|pagos)\b"
    r"|^(?:(?:la|lo)\s+)?(?:compre|pague|hice)\s+(?:con|en)\b"
)
_RX_NIEGA_AL_EMPEZAR = re.compile(r"^(?:(?:ya\s+)?no|nono|nop|na|perdon|disculpa|mal|uy|uh|me\s+equivoque|en\s+realidad)\b")
_RX_COMPRA = re.compile(r"\b(?:gaste|pague|compre|cargue|saque)\b")
_RX_OTRO_GASTO = re.compile(r"\b(?:ademas|tambien|otro\s+gasto|otra\s+compra|aparte)\b")
# Preguntas y avisos sobre la tarjeta, no sobre esta compra
_RX_OTRO_TEMA = re.compile(
    r"\?|\b(?:cuant[oa]s?|cuando|cual|venc(?:e|en|ia|io|imiento)|cierra|cierre|debo|resumen|limite|saldo)\b"
)
# "con otra", "esa no", "no fue con esa tarjeta", "cambiá la tarjeta": no es la propuesta
_RX_OTRA_TARJETA = re.compile(
    r"\b(?:con\s+)?(?:(?:la|una)\s+)?otra(?:\s+tarjeta)?\s*(?:$|[,.])"
    r"|\besa(?:\s+tarjeta)?\s+no\b|\bno\s+(?:(?:es|era|fue|use)\s+)?(?:con\s+)?esa(?:\s+tarjeta)?\b"
    r"|^(?:no\s*,?\s*)?cambi\w*\s+(?:de\s+|la\s+)?tarjeta$"
)


def es_propuesta_con_tarjeta(entidades: dict | None) -> bool:
    """Una sola compra con tarjeta (las listas se corrigen mandándolas de nuevo)."""
    return bool(entidades and entidades.get("tarjeta_id") and not entidades.get("transacciones_adicionales"))


def pasar_a_cuenta(entidades: dict) -> None:
    """Le saca la tarjeta a la compra: queda un gasto común por el total."""
    if es_propuesta_con_tarjeta(entidades):
        respuesta_tarjeta_wpp.quitar_tarjeta(entidades)


def nombra_una_tarjeta(mensaje: str, usuario: Usuario, db: Session, propuesta: ConversacionWpp) -> bool:
    """La compra propuesta es con tarjeta y el mensaje nombra una tarjeta, no una cuenta."""
    if not es_propuesta_con_tarjeta(propuesta.entidades):
        return False
    return bool(respuesta_tarjeta_wpp.leer(mensaje, _obtener_tarjetas_activas(usuario.id, db)).tarjetas)


def _corrige(norm: str, montos: list) -> bool:
    """False si el mensaje pregunta algo o cuenta otra compra ("gasté 3000 con la visa")."""
    if _RX_OTRO_TEMA.search(norm) or _RX_OTRO_GASTO.search(norm):
        return False
    if _RX_COMPRA.search(norm) and montos and not _RX_NIEGA_AL_EMPEZAR.search(norm):
        return False
    return bool(_RX_CORRIGE.search(norm))


def _montos(texto: str, tarjetas: list[TarjetaCredito]) -> list:
    terminaciones = "".join(t.nombre for t in tarjetas)
    return [m for m in montos_del_texto(texto) if str(m) not in terminaciones]


def _aplicar_monto_y_cuotas(entidades: dict, montos: list, cuotas: CuotasDichas | None) -> None:
    """Cambia el total y las cuotas. "eran 6 cuotas" sin monto reparte el mismo total en 6."""
    cantidad = int((cuotas and cuotas.cantidad) or entidades.get("cantidad_cuotas") or 1)
    total = entidades.get("monto_total") or entidades["monto"]
    if cuotas and cuotas.monto_cuota:
        total = cuotas.monto_cuota * cantidad
    elif montos:  # "no eran 90000, eran 80000": vale el último
        total = montos[-1]
    entidades["cantidad_cuotas"] = cantidad
    entidades["monto"] = entidades["monto_total"] = float(total)
    entidades["monto_cuota"] = float((cuotas and cuotas.monto_cuota) or round(Decimal(str(total)) / cantidad, 2))


def _aviso_de_cuotas(cuotas: CuotasDichas | None) -> str | None:
    if cuotas and cuotas.cantidad is None:
        return "¿Cuántas cuotas fueron? Decime, por ejemplo: _eran 6 cuotas_."
    if cuotas and not 1 <= cuotas.cantidad <= 48:
        return "Las cuotas tienen que ser entre 1 y 48."
    return None


def _responder(texto: str, db: Session, from_number: str) -> bool:
    db.commit()
    whatsapp_service.enviar_whatsapp(from_number, texto)
    return True


def corregir_tarjeta(
    mensaje: str, usuario: Usuario, db: Session, from_number: str,
    wamid: str | None, propuesta: ConversacionWpp,
) -> bool:
    """
    Si el mensaje dice que la compra propuesta fue con otra tarjeta o en otras cuotas, arma la
    propuesta de nuevo (o pregunta cuál, si puede ser más de una). También toma el monto y la fecha
    si vienen en el mismo mensaje ("eran 80000 con la amex"). False si no habla de eso.
    """
    from app.routers.whatsapp.handlers_menus import manejar_menu_tarjeta

    norm = normalizar_texto(mensaje)
    if not es_propuesta_con_tarjeta(propuesta.entidades):
        return _corregir_cuotas_sin_tarjeta(norm, usuario, db, from_number, wamid, propuesta)
    tarjetas = _obtener_tarjetas_activas(usuario.id, db)
    actual = next((t for t in tarjetas if str(t.id) == str(propuesta.entidades["tarjeta_id"])), None)
    cuotas = cuotas_dichas(norm)
    montos = _montos(cuotas.resto if cuotas else mensaje, tarjetas)
    if not _corrige(norm, montos):
        return False
    dicho = respuesta_tarjeta_wpp.leer(mensaje, tarjetas)
    entidades = dict(propuesta.entidades)
    if dicho.sin_tarjeta and not _RX_OTRA_TARJETA.search(norm):
        cuentas = respuesta_tarjeta_wpp.cuentas_nombradas(dicho.resto, usuario.id, db, entidades)
        return respuesta_tarjeta_wpp.pasar_a_cuenta(
            entidades, cuentas, mensaje, usuario, db, from_number, wamid, propuesta
        )
    aviso = _aviso_de_cuotas(cuotas)
    if aviso:
        return _responder(aviso, db, from_number)
    relativa = re.search(r"\b(?:ayer|anteayer|hoy)\b", norm)
    fecha_dicha = _parsear_fecha_texto(relativa.group(0) if relativa else mensaje)
    opciones = dicho.tarjetas
    generica = len(opciones) == len(tarjetas) > 1
    pregunta = False
    if (not opciones or generica) and _RX_OTRA_TARJETA.search(norm) and actual:
        opciones, dicho.excluidas = [], [actual]
    if not opciones and dicho.excluidas:
        cuentas = respuesta_tarjeta_wpp.cuentas_nombradas(dicho.resto, usuario.id, db, entidades)
        opciones = [t for t in tarjetas if t not in dicho.excluidas]
        if cuentas or not opciones:  # "no fue con la amex, fue con santander"
            return respuesta_tarjeta_wpp.pasar_a_cuenta(
                entidades, cuentas, mensaje, usuario, db, from_number, wamid, propuesta
            )
        pregunta = True
    elif actual and ((not opciones and cuotas) or (generica and (cuotas or montos or fecha_dicha))):
        opciones = [actual]  # "eran 6 cuotas", "eran 80000 con la tarjeta": sigue la misma
    if not opciones:
        return False
    if montos or cuotas:
        _aplicar_monto_y_cuotas(entidades, montos, cuotas)
    if fecha_dicha:
        entidades["fecha"] = fecha_dicha.isoformat()  # si no se puede usar, lo avisa la propuesta
    propuesta.slot_filling_estado = {
        **entidades, "datos_faltantes": ["tarjeta"], "opciones_menu_ids": ids_opciones_menu(opciones),
    }
    propuesta.slot_filling_activo = True
    propuesta.accion_ejecutada = "descartada_por_nueva_operacion"
    if len(opciones) == 1 and not pregunta:  # con una sola posible se contesta sola
        return manejar_menu_tarjeta("1", usuario, db, from_number, wamid=wamid, conv_activa=propuesta)
    return _responder(_generar_menu_tarjetas(opciones), db, from_number)


def _corregir_cuotas_sin_tarjeta(
    norm: str, usuario: Usuario, db: Session, from_number: str, wamid: str | None, propuesta: ConversacionWpp,
) -> bool:
    """ "No, eran 6 cuotas" sobre una compra en cuotas sin tarjeta que todavía no se confirmó."""
    entidades = dict(propuesta.entidades or {})
    cuotas = cuotas_dichas(norm)
    if not cuotas or not entidades.get("cuotas_sin_tarjeta") or not entidades.get("cuenta_cuotas_id"):
        return False
    montos = montos_del_texto(cuotas.resto)
    if not _corrige(norm, montos):
        return False
    aviso = _aviso_de_cuotas(cuotas)
    if aviso:
        return _responder(aviso, db, from_number)
    _aplicar_monto_y_cuotas(entidades, montos, cuotas)
    cuenta = db.get(Billetera, UUID(str(entidades["cuenta_cuotas_id"])))
    if cuotas.cantidad == 1:  # en un pago es un gasto común desde esa cuenta
        for clave in ("cuotas_sin_tarjeta", "tipo_flujo", "cuenta_cuotas_id", "primer_vencimiento"):
            entidades.pop(clave, None)
        return respuesta_tarjeta_wpp.pasar_a_cuenta(
            entidades, [cuenta], norm, usuario, db, from_number, wamid, propuesta
        )
    propuesta.accion_ejecutada = "descartada_por_nueva_operacion"
    texto = cuotas_sin_tarjeta_wpp.proponer(entidades, cuenta, db, usuario.id)
    cuotas_sin_tarjeta_wpp._responder(usuario, db, from_number, wamid, norm, texto, entidades, False)
    return True
