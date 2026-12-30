"""
Qué contestó la persona sobre con qué pagó: una tarjeta, "esa no", o que no fue con tarjeta
("fue con débito", "con efectivo", "con ninguna"). Sirve para la pregunta "¿Con qué tarjeta fue?" y
para corregir una compra con tarjeta sin confirmar. Sin IA.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.conversacion_wpp import ConversacionWpp
from app.models.tarjeta_credito import TarjetaCredito
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.cuentas_wpp import cuenta_por_defecto, nombre_wpp
from app.routers.whatsapp.cuotas_sin_tarjeta_wpp import _responder
from app.routers.whatsapp.db_lookups import _obtener_billeteras_activas
from app.routers.whatsapp.deshacer_corregir import _evaluar_correccion_billetera
from app.routers.whatsapp.lote_tarjeta_wpp import tarjetas_nombradas
from app.routers.whatsapp.propuestas import _construir_propuesta_transaccion
from app.routers.whatsapp.resolvers_cascada import (
    _generar_menu_billeteras,
    ids_opciones_menu,
    resolver_tarjeta_cascada,
)
from app.routers.whatsapp.tarjetas_texto_wpp import RX_DEBITO, limpio, separar_negadas
from app.services import whatsapp_service

_CLAVES_TARJETA = (
    "tarjeta", "tarjeta_id", "tarjeta_nombre", "tarjeta_billetera_id", "tarjetas_posibles_ids",
    "cantidad_cuotas", "monto_cuota", "monto_total", "opciones_menu_ids", "candidatas_tarjetas_ids",
)
_OTRA_FORMA = (
    r"(?:efectivo|cash|billetes?|plata\s+en\s+mano|debito|transferencia|transferi|transfer|qr|"
    r"(?:la\s+|una\s+|mi\s+)?cuenta|(?:la\s+)?caja\s+de\s+ahorros?)"
)
_RX_OTRA_FORMA = re.compile(rf"\b{_OTRA_FORMA}\b")
_RX_OTRA_FORMA_NEGADA = re.compile(
    rf"\b(?:no|ni|sin)\s+(?:(?:fue|era|fueron|eran|es|son|con|en|de|desde|por|la|el|mi|use|pague|tarjeta)\s+)*{_OTRA_FORMA}\b"
)
_RX_NINGUNA = re.compile(r"\bninguna\b")
_RX_GENERICA_NEGADA = re.compile(r"\b(?:tarjeta|tarje|credito|credi)\s*(?:$|,)")
# Un banco solo ("con galicia") puede ser la cuenta; con la red o la terminación es la tarjeta
_RX_RED = re.compile(r"\b(?:visa|visita|master|mastercard|amex|american|cabal|tarjeta|tarje|credito|\d{4})\b")


@dataclass
class ConQuePago:
    """`tarjetas`: las que nombró. `excluidas`: las que dijo que no. `resto`: lo dicho sin lo negado."""

    resto: str
    tarjetas: list[TarjetaCredito] = field(default_factory=list)
    excluidas: list[TarjetaCredito] = field(default_factory=list)
    sin_tarjeta: bool = False


def leer(mensaje: str, tarjetas: list[TarjetaCredito]) -> ConQuePago:
    """Entiende con qué dice que pagó, separando lo que negó ("no fue con la amex, fue con...")."""
    norm = _RX_OTRA_FORMA_NEGADA.sub(" , ", limpio(mensaje))
    resto, negadas = separar_negadas(norm, tarjetas)
    sin_debito = RX_DEBITO.sub(" ", resto)
    nombradas = tarjetas_nombradas(resto, tarjetas) if _RX_RED.search(sin_debito) else []
    excluidas: list[TarjetaCredito] = []
    if negadas:
        dichas = tarjetas_nombradas(re.sub(r"\b(?:no|ni|sin|nunca|tampoco)\b", " ", negadas), tarjetas)
        excluidas = [t for t in dichas if t not in nombradas] if len(dichas) < len(tarjetas) or len(tarjetas) == 1 else []
    generica_negada = bool(negadas and not excluidas and _RX_GENERICA_NEGADA.search(negadas))
    sin_tarjeta = not nombradas and bool(
        _RX_OTRA_FORMA.search(resto) or _RX_NINGUNA.search(resto) or generica_negada
    )
    return ConQuePago(resto, nombradas, excluidas, sin_tarjeta)


def solo_el_nombre(texto: str) -> str:
    """ "no, fue con la santander" → "santander"."""
    limpio_ = " ".join(re.sub(r"[,;.]", " ", texto).split())
    return re.sub(
        r"^(?:(?:no|si|fue|era|es|con|en|la|las|mi|de|del|el|mejor|perdon|creo|que)\s+)+", "", limpio_
    )


def elegir_tarjeta(
    mensaje: str, en_menu: list[TarjetaCredito], todas: list[TarjetaCredito]
) -> tuple[ConQuePago, TarjetaCredito | None, list[TarjetaCredito]]:
    """Lo que contestó a "¿Con qué tarjeta fue?", la tarjeta si es una sola y las que pueden ser."""
    dicho = leer(mensaje, todas)
    if dicho.sin_tarjeta:
        return dicho, None, []
    if len(dicho.tarjetas) == 1:
        return dicho, dicho.tarjetas[0], dicho.tarjetas
    # "la santander", "fue con galicia": si se preguntó la tarjeta, el banco es el de la tarjeta
    nombre = solo_el_nombre(dicho.resto)
    for tarjetas in (en_menu, todas):
        quedan = [t for t in tarjetas if t not in dicho.excluidas]
        una, varias = resolver_tarjeta_cascada(nombre, quedan)
        if varias:
            return dicho, una, varias
    return dicho, None, []


def cuentas_nombradas(resto: str, usuario_id: UUID, db: Session, entidades: dict) -> list[Billetera] | None:
    """
    Las cuentas que nombró la respuesta: una, varias si hay que preguntar cuál (también si la que
    nombró es en otra moneda) o ninguna. None si no nombró ninguna.
    """
    texto = " ".join(re.sub(r"[,;.]", " ", RX_DEBITO.sub(" ", resto)).split())
    propuesta = SimpleNamespace(entidades={"tipo": "egreso", "moneda": entidades.get("moneda")})
    es_cuenta, cuenta, varias, otra_moneda = _evaluar_correccion_billetera(texto, usuario_id, propuesta, db)
    if not es_cuenta:
        return None
    if otra_moneda:
        moneda = Moneda.USD if entidades.get("moneda") == "USD" else Moneda.ARS
        return _obtener_billeteras_activas(usuario_id, db, moneda=moneda)
    return [cuenta] if cuenta else varias


def quitar_tarjeta(entidades: dict) -> None:
    """Le saca la tarjeta a la compra: queda un gasto común por el total."""
    entidades["monto"] = entidades.get("monto_total") or entidades["monto"]
    for clave in _CLAVES_TARJETA:
        entidades.pop(clave, None)


def pasar_a_cuenta(
    entidades: dict, cuentas: list[Billetera] | None, mensaje: str, usuario: Usuario, db: Session,
    from_number: str, wamid: str | None, anterior: ConversacionWpp,
) -> bool:
    """
    La compra no fue con tarjeta: propone el gasto desde la cuenta que nombró o, si no nombró
    ninguna, desde la de siempre. Con más de una posible, pregunta de qué cuenta salió. `anterior`
    es la pregunta o la propuesta que queda reemplazada.
    """
    entidades = dict(entidades)
    quitar_tarjeta(entidades)
    moneda = Moneda.USD if entidades.get("moneda") == "USD" else Moneda.ARS
    todas = _obtener_billeteras_activas(usuario.id, db, moneda=moneda)
    supuesta = cuenta_por_defecto(todas) if cuentas is None else None
    posibles = [supuesta] if supuesta else (cuentas or todas)
    if not posibles:
        nombre = "dólares" if moneda == Moneda.USD else "pesos"
        whatsapp_service.enviar_whatsapp(
            from_number, f"No tenés cuentas en {nombre}. Creala en miargentum.com"
        )
        return True
    if anterior.slot_filling_activo:
        anterior.slot_filling_activo = False
    else:
        anterior.accion_ejecutada = "descartada_por_nueva_operacion"
    entidades["datos_faltantes"] = []
    falta = len(posibles) > 1
    if falta:
        texto = _generar_menu_billeteras(posibles, tipo="egreso")
        entidades["datos_faltantes"] = ["billetera_origen"]
        entidades["opciones_menu_ids"] = ids_opciones_menu(posibles)
    else:
        entidades["billetera_origen"] = entidades["billetera"] = nombre_wpp(posibles[0])
        entidades.pop("billetera_destino", None)
        texto = _construir_propuesta_transaccion(
            entidades, nombre_wpp(posibles[0]), se_asumio_principal=bool(supuesta),
            billetera_moneda=posibles[0].moneda, db=db, usuario_id=usuario.id,
        )
    _responder(usuario, db, from_number, wamid, mensaje, texto, entidades, falta)
    return True
