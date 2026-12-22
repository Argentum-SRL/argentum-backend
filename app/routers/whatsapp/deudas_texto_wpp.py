"""
Lee en criollo los pedidos de deudas que llegan por WhatsApp (7.1 T6), sin IA y sin base:
"me prestó 200 mil mi viejo", "le presté 50 lucas a Juan", "le devolví 20 a Juan", "Juan me
devolvió 20", "saqué un préstamo de 500 mil en 12 cuotas", "pedí un adelanto de 300 mil",
"¿cuánto debo?", "¿quién me debe?", "¿cuánto me debe Juan?" y "¿qué vence?".

Devuelve un PedidoDeuda o None (no es de deudas y sigue su camino). La persona y la cuenta
salen del texto original (con tildes y mayúsculas); la cuenta la resuelve deudas_wpp contra
las cuentas de la persona. Reglas en docs/reglas/deudas.md (sección T6).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from app.core.jerga import monedas_dolares_rx, monedas_pesos_rx, sufijo_multiplicador_rx
from app.routers.whatsapp.transferencias_texto import _extraer_monto_y_moneda, extraer_fecha

LARGO_MAXIMO_PERSONA = 40
PALABRAS_MAXIMAS_PERSONA = 4
CUOTAS_MAXIMAS = 120

# Altas y devoluciones (sobre el texto sin tildes y en minúsculas)
_RX_VERBOS = (
    ("prestamo", r"\b(?:saque|pedi|tome|me dieron|me otorgaron|me aprobaron|me acreditaron|"
                 r"me depositaron|me salio)\s+(?:un |el )?(?:prestamo|credito)(?: personal)?\b"),
    ("adelanto", r"\b(?:pedi|saque|tome|use|hice|me dieron|me acreditaron|me depositaron)\s+"
                 r"(?:un |el )?adelanto(?: de sueldo| del sueldo)?\b"),
    ("devolver", r"\b(?:(?:le|les) )?devolvi\b"),
    ("devolver", r"\b(?:le|les) pague\b(?=.*\b(?:lo que le debia|que le debia|"
                 r"lo que me presto)\b)"),
    ("cobrar", r"\bme devolvio\b"),
    ("cobrar", r"\bme pago\b(?=.*\b(?:lo que me debia|que me debia|lo que le preste)\b)"),
    ("debes_persona", r"\bme (?:presto|prestaron|dio prestad[oa]s?|paso prestad[oa]s?|"
                      r"dejo prestad[oa]s?)\b"),
    ("te_deben", r"\b(?:(?:le|les) )?(?:preste|prestamos|deje prestad[oa]s?|di prestad[oa]s?|"
                 r"pase prestad[oa]s?)\b"),
)

_RX_COLA_DEUDA = (
    r"\b(?:de )?(?:todo )?lo que (?:me|le) (?:presto|preste|debia|debo|habia prestado)\b|"
    r"\bque (?:me|le) (?:debia|debo|presto|preste)\b|\b(?:a pagar|para pagar|para devolver)\b"
)
_RX_RELLENO_INICIO = r"^(?:(?:che|bueno|hola|ey|ah|ya|recien|hoy|ayer|antes de ayer)\s*,?\s+)*"
_RX_DIAS = r"(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo)"
_RX_FECHA = (
    rf"\b(?:hoy|ayer|antes de ayer|anteayer|el {_RX_DIAS}(?: pasado)?|"
    r"el \d{1,2}(?:/\d{1,2}(?:/\d{2,4})?)?)\b"
)
_RX_MONTO = (
    r"(?:us\$\s*|u\$s\s*|\$\s*)?\d+(?:[.,]\d+)*"
    rf"(?:\s*{sufijo_multiplicador_rx()}\b)?"
    rf"(?:\s+(?:{monedas_pesos_rx()}|{monedas_dolares_rx()})(?![a-z]))?"
    r"|\b(?:un|medio) (?:palo|melon)\b|\buna luca\b"
)
_RX_CUOTAS = (
    r"\b(?:en |a )?(?P<n>\d{1,3}) cuotas?(?: (?:fijas|mensuales))?"
    rf"(?: de (?P<cuota>(?:\$\s*)?\d+(?:[.,]\d+)*(?:\s*{sufijo_multiplicador_rx()}\b)?))?\b"
)
_RX_DOLARES_SUELTO = rf"\b(?:en )?{monedas_dolares_rx()}(?![a-z])"
_RX_PREPOSICIONES = (
    r"^(?:a la|a los|a las|al|a|de la|del|de|en la|en el|en|por|con el|con|desde|le|les|el|la)"
    r"(?:\s+|$)"
)
_RX_RELLENO_PERSONA = (
    r"\b(?:la plata|plata|que|unos|unas|me|nomas|nada mas|y)\b"
)
_PREPOSICIONES_CUENTA = ("a", "al", "en", "de", "del", "desde", "por", "con", "la", "el")

# Consultas (texto completo, sin signos)
_RX_CONSULTAS = (
    ("consulta_debes", r"(?:cuanto|que) (?:plata )?debo(?: en total)?(?: hoy)?|"
                       r"(?:ver )?mis deudas|que deudas tengo|tengo deudas|"
                       r"a quien(?:es)? le(?:s)? debo(?: plata)?|cuales son mis deudas"),
    ("consulta_persona_debes", r"cuanto le debo a (?P<p>.+)"),
    ("consulta_persona_debes", r"cuanto (?:vale|es|seria)(?: hoy)? lo que le debo a (?P<p>.+?)"
                               r"(?: hoy| en (?:plata|pesos) de hoy)?"),
    ("consulta_te_deben", r"(?:quien|quienes) me debe(?:n)?(?: plata)?|cuanto me deben(?: en total)?|"
                          r"que me deben"),
    ("consulta_persona_te_debe", r"cuanto me debe (?P<p>.+)"),
    ("consulta_persona_te_debe", r"cuanto (?:vale|es|seria)(?: hoy)? lo que me debe (?P<p>.+?)"
                                 r"(?: hoy| en (?:plata|pesos) de hoy)?"),
    ("consulta_vence", r"que (?:me )?vence(?: (?:esta semana|pronto|en estos dias|estos dias))?|"
                       r"(?:que vencimientos tengo|mis vencimientos)"),
)


@dataclass
class PedidoDeuda:
    """Lo que entendió el bot del mensaje (montos en Decimal, moneda "ARS" o "USD")."""

    accion: str
    monto: Optional[Decimal] = None
    moneda: Optional[str] = None
    persona: Optional[str] = None
    cuotas: Optional[int] = None
    cuota: Optional[Decimal] = None
    lugar: Optional[str] = None
    fecha: Optional[date] = None
    palabras_resto: list[str] = field(default_factory=list)


def _alineado(texto: str) -> tuple[str, str]:
    """
    Devuelve (original con espacios simples, versión sin tildes y en minúsculas) con el mismo
    largo, para recortar del original lo que se encontró en la versión normalizada.
    """
    original = " ".join((texto or "").split())
    base = []
    for c in original:
        letra = unicodedata.normalize("NFD", c)[0].lower()
        base.append(letra if len(letra) == 1 else c)
    return original, "".join(base)


def _sin_signos(texto: str) -> str:
    return re.sub(r"[¿?¡!.,;:]+", " ", texto)


def _monto_y_moneda(fragmento: str) -> tuple[Optional[Decimal], Optional[str]]:
    frag = fragmento.replace("us$", " ").replace("u$s", " ").strip()
    if re.search(r"\b(?:un|medio) (?:palo|melon)\b", frag):
        valor = Decimal("500000") if frag.startswith("medio") else Decimal("1000000")
        return valor, None
    if "una luca" in frag:
        return Decimal("1000"), None
    valor, moneda, _resto = _extraer_monto_y_moneda(frag)
    if "us$" in fragmento or "u$s" in fragmento:
        moneda = "USD"
    return valor, moneda


def _tapar(norm: str, inicio: int, fin: int) -> str:
    return norm[:inicio] + " " * (fin - inicio) + norm[fin:]


def _limpiar_persona(texto: str) -> str:
    persona = " ".join(texto.split())
    for _ in range(3):
        nueva = re.sub(_RX_PREPOSICIONES, "", persona, flags=re.IGNORECASE)
        if nueva == persona:
            break
        persona = nueva
    return persona.strip(" ,")


def _consulta(norm: str, original: str) -> Optional[PedidoDeuda]:
    limpio_norm = " ".join(_sin_signos(norm).split())
    limpio_orig = " ".join(_sin_signos(original).split())
    limpio_norm = re.sub(r"^(?:(?:che|y|bueno|hola)\s+)+", "", limpio_norm)
    corrido = len(" ".join(_sin_signos(original).split())) - len(limpio_norm)
    for accion, rx in _RX_CONSULTAS:
        m = re.fullmatch(rx, limpio_norm)
        if not m:
            continue
        persona = None
        if "p" in (m.groupdict() or {}):
            inicio = m.start("p") + corrido
            persona = _limpiar_persona(limpio_orig[inicio:inicio + len(m.group("p"))])
            if not _persona_aceptable(persona):
                return None
        return PedidoDeuda(accion=accion, persona=persona)
    return None


def _persona_aceptable(persona: Optional[str]) -> bool:
    if not persona:
        return False
    if re.search(r"\d", persona):
        return False
    return (
        len(persona) <= LARGO_MAXIMO_PERSONA
        and len(persona.split()) <= PALABRAS_MAXIMAS_PERSONA
    )


def leer_pedido(texto: str, hoy: date) -> Optional[PedidoDeuda]:
    """Interpreta el mensaje; None si no es un pedido de deudas."""
    original, norm = _alineado(texto)
    if not norm or len(norm) > 160:
        return None
    consulta = _consulta(norm, original)
    if consulta is not None:
        return consulta
    if "?" in norm or re.match(r"^(?:cuanto|quien|como|puedo|me puedo|si |conviene|deberia)", norm):
        return None

    accion = None
    verbo = None
    for nombre, rx in _RX_VERBOS:
        m = re.search(rx, norm)
        if m:
            accion, verbo = nombre, m
            break
    if accion is None:
        return None

    prefijo = re.sub(_RX_RELLENO_INICIO, "", norm[:verbo.start()]).strip(" ,")
    if accion in ("prestamo", "adelanto"):
        if prefijo:
            return None
    elif prefijo and (
        re.search(r"\d", prefijo) or len(prefijo.split()) > PALABRAS_MAXIMAS_PERSONA + 1
    ):
        return None

    trabajo = _tapar(norm, verbo.start(), verbo.end())
    pedido = PedidoDeuda(accion=accion)

    if accion == "prestamo":
        m_cuotas = re.search(_RX_CUOTAS, trabajo)
        if m_cuotas:
            pedido.cuotas = int(m_cuotas.group("n"))
            if m_cuotas.group("cuota"):
                pedido.cuota, _ = _monto_y_moneda(m_cuotas.group("cuota"))
            trabajo = _tapar(trabajo, m_cuotas.start(), m_cuotas.end())
            if not 1 <= pedido.cuotas <= CUOTAS_MAXIMAS:
                return None

    m_fecha = re.search(_RX_FECHA, trabajo)
    if m_fecha:
        pedido.fecha, _ = extraer_fecha(m_fecha.group(0), hoy)
        trabajo = _tapar(trabajo, m_fecha.start(), m_fecha.end())

    m_monto = re.search(_RX_MONTO, trabajo)
    if not m_monto:
        return None
    pedido.monto, pedido.moneda = _monto_y_moneda(m_monto.group(0))
    if pedido.monto is None or pedido.monto <= 0:
        return None
    trabajo = _tapar(trabajo, m_monto.start(), m_monto.end())
    if re.search(_RX_DOLARES_SUELTO, trabajo):
        pedido.moneda = "USD"
        trabajo = re.sub(_RX_DOLARES_SUELTO, lambda x: " " * len(x.group(0)), trabajo)
    if accion in ("prestamo", "adelanto"):
        trabajo = re.sub(r"\b(?:de sueldo|del sueldo|sueldo)\b",
                         lambda x: " " * len(x.group(0)), trabajo)
    trabajo = re.sub(_RX_COLA_DEUDA, lambda x: " " * len(x.group(0)), trabajo)
    trabajo = " " * (len(trabajo) - len(trabajo.lstrip())) + re.sub(
        _RX_RELLENO_INICIO, lambda x: " " * len(x.group(0)), trabajo.lstrip()
    )
    trabajo = re.sub(_RX_RELLENO_PERSONA, lambda x: " " * len(x.group(0)), trabajo)

    # Lo que queda del original (con tildes y mayúsculas), en el orden en que lo escribió
    palabras: list[str] = []
    for m in re.finditer(r"\S+", trabajo):
        palabras.append(original[m.start():m.end()].strip(" ,."))
    pedido.palabras_resto = [p for p in palabras if p]
    if accion in ("prestamo", "adelanto"):
        pedido.lugar = _limpiar_persona(" ".join(pedido.palabras_resto)) or None
        return pedido
    pedido.persona = _limpiar_persona(" ".join(pedido.palabras_resto)) or None
    if not _persona_aceptable(pedido.persona):
        return None
    return pedido


def _plano(palabra: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", palabra.lower())
        if unicodedata.category(c) != "Mn"
    )


def separar_cuenta(palabras: list[str], es_cuenta) -> tuple[str, Optional[str]]:
    """
    Separa una cuenta escrita al final ("... a Juan desde Galicia", "... en efectivo"):
    prueba cada cola que empieza después de una preposición, de la más corta a la más larga;
    es_cuenta(texto) dice si nombra una cuenta de la persona. Devuelve (persona, cuenta
    escrita o None).
    """
    for i in range(len(palabras) - 1, 0, -1):
        if _plano(palabras[i - 1]) in _PREPOSICIONES_CUENTA:
            cola = " ".join(palabras[i:])
            if es_cuenta(cola):
                return _limpiar_persona(" ".join(palabras[:i - 1])), cola
    return _limpiar_persona(" ".join(palabras)), None


def nombre_para_guardar(persona: str) -> str:
    """Primera letra en mayúscula; el resto como lo escribió ("mi viejo" -> "Mi viejo")."""
    persona = " ".join(persona.split())
    return persona[:1].upper() + persona[1:]


def quien_wpp(nombre: str, al_inicio: bool = False) -> str:
    """Cómo lo nombra el bot: "Mi viejo" -> "tu viejo" (o "Tu viejo" al empezar la frase)."""
    m = re.match(r"^(mis|mi|mí)\s+(.+)$", nombre, flags=re.IGNORECASE)
    texto = f"{'tus' if m.group(1).lower() == 'mis' else 'tu'} {m.group(2)}" if m else nombre
    return texto[:1].upper() + texto[1:] if al_inicio else texto
