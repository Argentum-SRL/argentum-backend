"""
Lee en criollo las preguntas para salir de las deudas que llegan por WhatsApp (7.1 T8b), sin IA
y sin base:

- Plan: "¿cómo salgo de las deudas?", "¿qué deuda pago primero?", "si pongo 50 mil más por mes,
  ¿cuándo termino?", "¿cómo salgo de mis deudas en dólares?".
- Falta plata: "me faltan 100 mil, ¿qué me conviene?", "necesito 200 lucas a 3 meses", "¿de dónde
  saco 100 mil?", "me falta plata, ¿qué hago?".
- Atrasos: "¿qué pasa si no pago?", "¿qué pasa si no pago el préstamo de Galicia?", "¿qué pasa si
  no le pago a Juan?", "¿qué hago si Juan no me paga?".

El mensaje entero tiene que ser la pregunta: si sobra algo ("¿qué pasa si no pago el alquiler?",
"me faltan 100 mil para la meta"), devuelve None y sigue su camino. Reglas en docs/reglas/deudas.md
(T8b).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from app.routers.whatsapp.deudas_texto_wpp import (
    _RX_MONTO,
    _alineado,
    _limpiar_persona,
    _monto_y_moneda,
    _persona_aceptable,
    _sin_signos,
)

LARGO_MAXIMO = 160
# Menos que esto en pesos es un error de tipeo ("me faltan 80"): no se adivina.
MONTO_MINIMO_PESOS = Decimal("1000")

PLAN = "plan_salida"
FALTA = "falta_plata"
ATRASO = "que_pasa_si_no_pago"

# A qué se refiere una pregunta de atrasos.
TODO, PRESTAMO, TARJETA, PERSONA, ME_DEBE = "todo", "prestamo", "tarjeta", "persona", "me_debe"


@dataclass
class PedidoSalida:
    """Lo que entendió el bot de la pregunta."""

    accion: str
    monto: Optional[Decimal] = None  # lo de más por mes (plan) o lo que falta
    moneda: Optional[str] = None
    meses: Optional[int] = None  # en cuánto lo devuelve; 0 = al cobrar; None = no lo dijo
    nombra_deudas: bool = False
    sobre: Optional[str] = None  # solo atrasos
    nombre: Optional[str] = None  # la persona o el banco que nombró


_RX_INICIO = r"^(?:(?:che|hola|bueno|buenas|ey|ok|dale|entonces|y|ah|argentum)\s+)+"
_RX_FINAL = r"(?:\s+(?:por favor|porfa|gracias|che|entonces))+$"
_DEUDAS = r"(?:(?:todas )?(?:las|mis|estas) deudas|(?:la|mi|esta) deuda|deudas|lo que debo)"
_EN_MONEDA = r"(?: en (?P<mon>dolares|usd|pesos))?"

_RX_PLAN = (
    rf"(?:como (?:hago para |puedo |podria |hacemos para )?(?:salgo|salir)|"
    rf"(?:quiero|necesito|ayudame a|como hago para) salir|cuando (?:salgo|voy a salir))"
    rf" de {_DEUDAS}{_EN_MONEDA}",
    rf"(?:(?:armame|haceme|dame|mostrame|quiero) )?(?:un |el |mi )?plan para salir"
    rf"(?: de {_DEUDAS})?{_EN_MONEDA}",
    rf"(?:como|cuando) (?:termino|puedo terminar|voy a terminar) (?:de pagar|con) {_DEUDAS}{_EN_MONEDA}",
    r"(?:que|cual)(?: deudas?| de (?:las|mis) deudas)? (?:pago|(?:me )?conviene pagar|"
    rf"tengo que pagar|deberia pagar|cancelo) (?:primero|antes){_EN_MONEDA}",
    rf"por (?:cual|que) deuda (?:empiezo|arranco)(?: a pagar)?{_EN_MONEDA}",
    rf"en que orden (?:pago|(?:me )?conviene pagar) {_DEUDAS}{_EN_MONEDA}",
)

_POR_MES = r"(?:por mes|al mes|mensuales|todos los meses|cada mes)"
_RX_CON_EXTRA = (
    r"(?P<antes>si|con|puedo|podria|pudiera|tengo)(?: (?:pongo|pusiera|poner|sumo|sumara|sumar|"
    r"agrego|agregara|agregar|meto|pago|pagara|pagar))?(?: (?:unos|como))? # ?"
    rf"(?P<mas>de mas|mas|extras?)?(?: {_POR_MES}| (?P<mas2>de mas|mas|extras?) {_POR_MES}|"
    rf"{_POR_MES} (?P<mas3>de mas|mas))"
    rf"(?P<cola> (?:(?:a|para|en|de) {_DEUDAS}|(?:para )?(?:pagar|salir de) {_DEUDAS}|"
    rf"(?:cuando|como) (?:termino|salgo)(?: de(?: pagar)?(?: {_DEUDAS})?)?|que pasa))?"
)

# "a 3 meses", "en 6 cuotas", "hasta que cobre"
_NUMEROS = {"un": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "doce": 12}
_RX_PLAZO = (
    r"\b(?:(?:y )?(?:los|la|lo) devuelvo )?(?:a|en|por|para devolver en|para dentro de) "
    r"(?P<n>\d{1,2}|un|una|dos|tres|cuatro|cinco|seis|doce) (?P<u>mes(?:es)?|cuotas?|anos?)\b"
)
_RX_AL_COBRAR = (
    r"\bhasta (?:que cobre|que me paguen|cobrar|fin de mes|"
    r"(?:el |mi )?(?:proximo )?(?:sueldo|cobro|aguinaldo))\b"
)

_QUE_HAGO = (
    r"(?:(?:y )?(?:no se )?(?:que (?:me )?conviene|cual (?:me )?conviene|que hago|que puedo hacer|"
    r"que opciones tengo|que me recomendas|cual es la mejor opcion|como hago|"
    r"(?:de )?donde (?:los |la )?(?:saco|consigo)|como (?:los |la )?consigo))"
)
_PARA = (
    r"(?:para (?:llegar(?: a fin de mes)?|fin de mes|este mes|"
    r"pagar(?: (?:el|la|las|los|mis?) [a-z]+(?: de [a-z]+)?)?))"
)
_RX_FALTA = (
    r"(?:(?:no llego(?: a fin de mes)?|estoy corto|estoy corta) )?"
    r"(?:me falta(?:n|ria|rian)?|(?:necesito|preciso)(?: conseguir| juntar)?|tengo que conseguir)"
    rf"(?: (?:unos|unas|como))? #(?: prestad[oa]s?)?(?: {_PARA})?(?: prestad[oa]s?)?(?: {_QUE_HAGO})*",
    r"(?:que (?:me )?conviene|que hago|que puedo hacer|como hago|como me arreglo) si "
    rf"(?:me falta(?:n)?|necesito) (?:unos |unas |como )?#(?: {_PARA})?",
    r"(?:de donde (?:saco|puedo sacar)|(?:como|donde) (?:consigo|puedo conseguir)) "
    r"(?:unos |unas |como )?#(?: prestad[oa]s?)?",
    r"(?:necesito|quiero(?: pedir| sacar)?|estoy por (?:pedir|sacar)|(?:me )?conviene (?:pedir|sacar)) "
    r"(?:un )?(?:prestamo|credito)(?: personal)? (?:de|por) #(?: (?:me )?conviene| que (?:me )?conviene)?",
)
_OPCION = r"(?:un |una |el |la )?(?:prestamo|credito|adelanto(?: de sueldo)?|descubierto|tarjeta)"
_RX_FALTA_SIN_MONTO = (
    rf"(?:me falta|necesito|preciso) (?:plata|guita)(?: prestada)?(?: {_PARA})?(?: {_QUE_HAGO})*",
    rf"(?:que (?:me )?conviene|que hago|que puedo hacer|como hago) si (?:me falta|necesito) (?:plata|guita)(?: {_PARA})?",
    rf"(?:de donde saco|como consigo|donde consigo) (?:plata|guita)(?: prestada)?(?: {_PARA})?",
    rf"que (?:me )?conviene(?: mas)?(?: pedir)? {_OPCION} o {_OPCION}",
)

_NO_PAGO = (
    r"(?:no (?:pago|puedo pagar|llego a pagar|llego con|pagara)|dejo de pagar|me atraso(?: con| en)?)"
)
_COSA = (
    r"(?:(?P<pre>(?:(?:la|las|una|mi|mis) cuotas? (?:del|de mi|de un|de los) )?"
    r"(?:(?:el|mi|un|los|mis) )?(?:prestamos?|creditos?))(?: (?:de la|del|de) (?P<lugar>.+?))?|"
    r"(?P<tar>(?:la|mi|una) tarjeta(?: de credito)?|el resumen(?: de la tarjeta)?)|"
    r"(?:la|las|una|mis?) cuotas?|(?:la|las|mi|mis|una) deudas?|lo que debo|al banco|el banco)"
)
_COLA_ATRASO = r"(?: (?:a tiempo|en fecha|este mes|mas))?"
_RX_ATRASO = (
    rf"que pasa(?:ria)? si {_NO_PAGO}(?: {_COSA})?{_COLA_ATRASO}",
    rf"(?:estoy|quede) atrasad[oa](?: con {_COSA})? (?:que hago|que pasa|que puedo hacer)",
    rf"me atrase(?: con {_COSA})? (?:que hago|que pasa|que puedo hacer)",
    r"que (?:hago|pasa) con (?:el atraso|los atrasos|lo atrasado|(?:la|las|mi|mis) "
    r"(?:deudas?|cuotas?) atrasadas?)",
    r"que significa (?:el|un|mi|tener un) atraso",
    r"que pasa(?:ria)? si no le (?:pago|devuelvo|puedo pagar)(?: (?:la plata|la deuda|lo que le debo))? al banco",
)
_LO_QUE_DEBE = r"(?:la plata|lo que me debe|la deuda)"
_RX_ATRASO_PERSONA = (
    r"que pasa(?:ria)? si no le (?:pago|devuelvo|puedo pagar|puedo devolver)"
    r"(?: (?:la plata|la deuda|lo que le debo))? a (?P<p>.+)",
)
_RX_ME_DEBE = (
    rf"que (?:hago|pasa) si (?P<p>.+?) no me (?:paga|devuelve|pago|devolvio)(?: {_LO_QUE_DEBE})?",
    rf"que (?:hago|pasa) si no me (?:paga|devuelve)(?: {_LO_QUE_DEBE})? (?P<p>.+)",
)


def _algun(rxs: tuple[str, ...], texto: str) -> Optional[re.Match]:
    return next((m for rx in rxs if (m := re.fullmatch(rx, texto))), None)


def _limpio(texto: str) -> str:
    """Sin signos, sin saludo al principio ni cortesía al final."""
    t = " ".join(_sin_signos(texto).split())
    return re.sub(_RX_FINAL, "", re.sub(_RX_INICIO, "", t))


def _moneda_dicha(m: re.Match) -> Optional[str]:
    dicha = m.groupdict().get("mon")
    return None if dicha is None else ("ARS" if dicha == "pesos" else "USD")


def _sacar_plazo(texto: str) -> tuple[Optional[int], str]:
    """(meses, texto sin el plazo); hasta cobrar es 0."""
    m = re.search(_RX_AL_COBRAR, texto)
    if m:
        return 0, texto[:m.start()] + " " + texto[m.end():]
    m = re.search(_RX_PLAZO, texto)
    if not m:
        return None, texto
    n = _NUMEROS.get(m.group("n")) or int(m.group("n"))
    meses = n * 12 if m.group("u").startswith("ano") else n
    return meses, texto[:m.start()] + " " + texto[m.end():]


def _sacar_monto(texto: str) -> tuple[Optional[Decimal], Optional[str], str]:
    """(monto, moneda, texto con # en su lugar)."""
    m = re.search(_RX_MONTO, texto)
    if not m:
        return None, None, texto
    monto, moneda = _monto_y_moneda(m.group(0))
    if monto is None or monto <= 0:
        return None, None, texto
    return monto, moneda, f"{texto[:m.start()]} # {texto[m.end():]}"


def _leer_plan(norm: str) -> Optional[PedidoSalida]:
    limpio = _limpio(norm)
    m = _algun(_RX_PLAN, limpio)
    if m:
        return PedidoSalida(
            PLAN, moneda=_moneda_dicha(m), nombra_deudas=bool(re.search(r"deuda|debo|salir", limpio))
        )
    monto, moneda, resto = _sacar_monto(norm)
    if monto is None:
        return None
    m = re.fullmatch(_RX_CON_EXTRA, _limpio(resto))
    if not m:
        return None
    dijo_mas = any(m.group(g) for g in ("mas", "mas2", "mas3"))
    if not (m.group("cola") or (dijo_mas and m.group("antes") in ("si", "con"))):
        return None  # "puedo pagar 50 mil por mes" no habla de las deudas
    return PedidoSalida(PLAN, monto=monto, moneda=moneda or "ARS")


def _leer_falta(norm: str) -> Optional[PedidoSalida]:
    if _algun(_RX_FALTA_SIN_MONTO, _limpio(norm)):
        return PedidoSalida(FALTA)
    meses, resto = _sacar_plazo(norm)
    monto, moneda, resto = _sacar_monto(resto)
    if monto is None or not _algun(_RX_FALTA, _limpio(resto)):
        return None
    if moneda != "USD" and monto < MONTO_MINIMO_PESOS:
        return None
    return PedidoSalida(FALTA, monto=monto, moneda=moneda or "ARS", meses=meses)


def _leer_atraso(norm: str) -> Optional[PedidoSalida]:
    limpio = _limpio(norm)
    for rxs, sobre in ((_RX_ATRASO_PERSONA, PERSONA), (_RX_ME_DEBE, ME_DEBE)):
        m = _algun(rxs, limpio)
        if m:
            nombre = _limpiar_persona(m.group("p"))
            return PedidoSalida(ATRASO, sobre=sobre, nombre=nombre) if _persona_aceptable(nombre) else None
    m = _algun(_RX_ATRASO, limpio)
    if m is None:
        return None
    grupos = m.groupdict()
    if grupos.get("tar"):
        return PedidoSalida(ATRASO, sobre=TARJETA)
    if grupos.get("pre"):
        return PedidoSalida(ATRASO, sobre=PRESTAMO, nombre=grupos.get("lugar"))
    return PedidoSalida(ATRASO, sobre=TODO)


def leer_salida(texto: str) -> Optional[PedidoSalida]:
    """Interpreta la pregunta; None si no es de estas tres."""
    _original, norm = _alineado(texto)
    if not norm or len(norm) > LARGO_MAXIMO:
        return None
    return _leer_plan(norm) or _leer_falta(norm) or _leer_atraso(norm)
