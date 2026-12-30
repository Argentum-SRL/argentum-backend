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

from app.core.jerga import (
    MILLONES,
    MULTIPLICADORES,
    PALABRAS_DOLARES,
    monedas_dolares_rx,
    monedas_pesos_rx,
    sufijo_multiplicador_rx,
)
from app.routers.whatsapp.montos_palabras import (
    CENTENAS,
    DECENAS,
    ESPECIALES_10_19,
    UNIDADES,
    VEINTI,
    buscar_monto,
    monto_en_palabras,
)
from app.routers.whatsapp.transferencias_texto import extraer_fecha

LARGO_MAXIMO_PERSONA = 40
PALABRAS_MAXIMAS_PERSONA = 4
CUOTAS_MAXIMAS = 120

# Altas y devoluciones (sobre el texto sin tildes y en minúsculas)
_RX_VERBOS = (
    ("prestamo", r"\b(?:saque|pedi|tome|me dieron|me otorgaron|me aprobaron|me acreditaron|"
                 r"me depositaron|me salio)\s+(?:un |el )?(?:prestamo|credito)(?: personal)?\b"),
    ("adelanto", r"\b(?:pedi|saque|tome|use|hice|me dieron|me acreditaron|me depositaron)\s+"
                 r"(?:un |el )?adelanto(?: de sueldo| del sueldo)?\b"),
    ("adelanto", r"\bme adelantaron\b(?=.*\b(?:del |de )?sueldo\b)"),
    ("devolver", r"\b(?:(?:le|les) )?devolvi\b"),
    ("devolver", r"\b(?:le|les) pague\b(?=.*\b(?:lo que le debia|que le debia|"
                 r"lo que me presto|de la deuda)\b)"),
    ("devolver", r"\b(?:le|les) (?:deje|di|pase|pague|transferi)\b"
                 r"(?=.*\bque me (?:habia|habian) prestado\b)"),
    ("cobrar", r"\bme devolvio\b"),
    ("cobrar", r"\bme (?:pago|dio|paso|transfirio)\b"
               r"(?=.*\b(?:(?:de )?lo que me (?:debe|debia)|que me (?:debe|debia)|"
               r"lo que le preste)\b)"),
    ("debes_persona", r"\b(?:me (?:presto|prestaron|dio prestad[oa]s?|paso prestad[oa]s?|"
                      r"dejo prestad[oa]s?)|(?:(?:le|les) )?pedi prestad[oa]s?)\b"),
    ("te_deben", r"\b(?:(?:le|les) )?(?:preste|prestamos|deje prestad[oa]s?|di prestad[oa]s?|"
                 r"pase prestad[oa]s?)\b"),
    ("te_deben", r"\b(?:(?:le|les) )?deje\b(?=.*\bprestad[oa]s?\b)"),
)

_RX_RELLENO_INICIO = r"^(?:(?:che|bueno|hola|ey|ah|ya|recien|hoy|ayer|antes de ayer)\s*,?\s+)*"
_RX_DIAS = r"(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo)"
_RX_MESES = (
    r"(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre)"
)
_RX_FECHA = (
    rf"\b(?:hoy|ayer|antes de ayer|anteayer|el {_RX_DIAS}(?: pasado)?|"
    rf"el \d{{1,2}} de {_RX_MESES}(?: de \d{{4}})?|"
    r"el \d{1,2}(?:/\d{1,2}(?:/\d{2,4})?)?)\b"
)
# Palabras numéricas y multiplicadores para montos en palabras (sin palabras sueltas sin multiplicador)
_PALABRAS_NUM = sorted(
    set(UNIDADES) | set(ESPECIALES_10_19) | set(VEINTI) | set(DECENAS) | set(CENTENAS),
    key=lambda p: (-len(p), p),
)
_PALABRA_NUM_RX = "(?:" + "|".join(_PALABRAS_NUM) + ")"
_MULT_PALABRAS = sorted(
    {
        "".join(c for c in unicodedata.normalize("NFD", p) if unicodedata.category(c) != "Mn")
        for p in (*MULTIPLICADORES, *MILLONES)
        if p != "k"
    },
    key=lambda p: (-len(p), p),
)
_MULT_PALABRA_RX = "(?:" + "|".join(_MULT_PALABRAS) + ")"
_MULT_SINGULAR = sorted(
    [p for p in _MULT_PALABRAS if p != "mil" and not p.endswith("s")],
    key=lambda p: (-len(p), p),
)
_MULT_SINGULAR_RX = "(?:" + "|".join(_MULT_SINGULAR) + ")"
_MONEDA_SUFIJO_RX = (
    rf"(?:\s+de\s+(?:pesos?|d[oó]lares?)(?![a-z])|"
    rf"\s+(?:{monedas_pesos_rx()}|{monedas_dolares_rx()})(?![a-z]))?"
)
_RX_MONTO = (
    r"(?:us\$\s*|u\$s\s*|\$\s*)?\d+(?:[.,]\d+)*"
    rf"(?:\s*{sufijo_multiplicador_rx()}(?:\s+y\s+medi[oa])?\b)?"
    rf"{_MONEDA_SUFIJO_RX}"
    rf"|\b(?:(?:{_PALABRA_NUM_RX}|medi[oa])(?:\s+(?:y\s+)?{_PALABRA_NUM_RX})*\s+"
    rf"{_MULT_PALABRA_RX}(?:\s+y\s+medi[oa])?|"
    rf"{_MULT_SINGULAR_RX}\s+y\s+medi[oa]|mil)\b"
    rf"{_MONEDA_SUFIJO_RX}"
)
_RX_COLA_FINAL = (
    r"\bhasta\b.*$|"
    r"\bque me (?:lo|la|los|las) devuelve\b.*$|"
    r"\bque se (?:lo|la|los|las) devuelvo\b.*$|"
    r"\by me (?:lo|la|los|las) devuelve\b.*$|"
    r"\bpara\b(?!\s+pagar\b).*$|"
    r"\bpor (?:el|la|los|las|un|una)\b.*$"
)
_RX_Y_PICO = r"\by (?:pico|algo|monedas|chirolas)\b"
# "que me había prestado el auto": lo prestado es una cosa, no plata
_RX_PRESTO_ALGO = r"\bque me (?:habia|habian) prestado\s+(?P<algo>.+)$"
_RX_ALGO_ES_PLATA = (
    r"^(?:(?:el|la|los|las|esa|ese|unos|unas|un|una|algo de|de) )*(?:plata|guita|dinero|efectivo|"
    rf"{monedas_pesos_rx()}|{monedas_dolares_rx()}|{sufijo_multiplicador_rx()}|"
    r"\d|hoy|ayer|anteayer|antes|para|por|en|hace|cuando|mes|ano|semana|dia|"
    rf"otro|otra|vez|{_RX_DIAS}|{_RX_MESES})\b"
)
# A quien no se le devuelve como a una persona ("le pagué 50 mil al banco de la deuda")
_RX_NO_ES_ACREEDOR = (
    r"^(?:(?:el|la|los|las|un|una|mi|mis) )?(?:bancos?|tarjetas?|financieras?|visa|master|mastercard|"
    r"amex|prestamos?|creditos?)\b"
)
_RX_COLA_DEUDA = (
    rf"\bde (?:los|las) (?:{_RX_MONTO})\s+que (?:me|le) (?:debia|debe|debo|presto|preste)\b|"
    r"\b(?:de )?lo que me (?:debe|debia) (?:del|de la|de los|de las) .*$|"
    r"\bque (?:me|le) (?:habia|habian) prestado\b(?: (?:(?:la |esa )?(?:plata|guita)|dinero|efectivo|"
    r"(?:el|la) (?:mes|ano|semana) pasad[oa]|el otro dia|la otra vez|hace .*$))?|\bque me pidio\b|"
    r"\b(?:de )?(?:todo )?lo que (?:me|le) (?:presto|preste|debia|debe|debo|habia prestado)\b|"
    r"\bque (?:me|le) (?:debia|debe|debo|presto|preste)\b|"
    r"\bya no (?:me|le|les) (?:debe|deben|debo)(?: nada)?\b|"
    r"\b(?:a pagar|para pagar|de la deuda)\b"
)
_RX_CUOTAS = (
    r"\b(?:(?:en |a )?(?P<n>\d{1,3}) (?:cuotas?|pagos?)|"
    r"(?:en |a )(?P<n2>\d{1,3}) (?:veces|meses))"
    r"(?: (?:fijas|mensuales))?"
    rf"(?: de (?P<cuota>(?:\$\s*)?\d+(?:[.,]\d+)*"
    rf"(?:\s*{sufijo_multiplicador_rx()}(?:\s+y\s+medi[oa])?\b)?))?\b"
)
_RX_DOLARES_SUELTO = rf"\b(?:en )?{monedas_dolares_rx()}(?![a-z])"
_RX_PREPOSICIONES = (
    r"^(?:a la|a los|a las|al|a|de la|del|de|en la|en el|en|por|con el|con|desde|le|les|el|la)"
    r"(?:\s+|$)"
)
_RX_PREPOSICION_FINAL = r"(?:^|\s+)(?:de la|de los|de las|del|de|por|en|a|al|con|desde|para)$"
_RX_RELLENO_PERSONA = (
    r"\b(?:la plata|plata|que|unos|unas|me|nomas|nada mas|y|prestad[oa]s?)\b"
)
_PREPOSICIONES_CUENTA = ("a", "al", "en", "de", "del", "desde", "por", "con", "la", "el")
_NO_SON_PERSONA = frozenset({
    "te", "me", "se", "no", "si", "lo", "los", "la", "las", "ya",
    "un", "una", "y", "media", "medio", "millones", "todo", "nada", "eso",
})
_COMERCIOS_REINTEGRO = frozenset({
    "super", "supermercado", "kiosco", "farmacia", "tienda", "negocio", "local",
    "banco", "tarjeta", "obra social", "prepaga", "mercado pago", "mercado libre",
    "afip", "arca",
})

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
    # Lo escrito en "por el ..." o "para ... desde el ...": se usa solo si nombra una cuenta
    palabras_cola: list[str] = field(default_factory=list)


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
    frag = fragmento.strip()
    moneda: Optional[str] = None
    if re.search(r"us\$|u\$s", frag, re.IGNORECASE):
        moneda = "USD"
        frag = re.sub(r"us\$|u\$s", " ", frag, flags=re.IGNORECASE).strip()
    m_mon = re.search(
        rf"\s+(?:de\s+)?({monedas_dolares_rx()}|{monedas_pesos_rx()})$",
        frag,
        re.IGNORECASE,
    )
    if m_mon:
        w = m_mon.group(1).lower()
        moneda = "USD" if w in PALABRAS_DOLARES else "ARS"
        frag = frag[:m_mon.start()].strip()
    if re.search(r"\d", frag):
        valor, _ = buscar_monto(frag)
    else:
        valor = monto_en_palabras(frag)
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


def _limpiar_lugar(texto: str) -> str:
    lugar = _limpiar_persona(texto)
    for _ in range(3):
        nuevo = re.sub(_RX_PREPOSICION_FINAL, "", lugar, flags=re.IGNORECASE).strip(" ,")
        if nuevo == lugar:
            break
        lugar = nuevo
    return lugar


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
    if _plano(persona.strip()) in _NO_SON_PERSONA:
        return False
    return (
        len(persona) <= LARGO_MAXIMO_PERSONA
        and len(persona.split()) <= PALABRAS_MAXIMAS_PERSONA
    )


def _tapar_todo(rx: str, texto: str) -> str:
    return re.sub(rx, lambda x: " " * len(x.group(0)), texto)


def _tapar_colas(trabajo: str) -> tuple[str, list[tuple[int, int]]]:
    """
    Tapa "para el alquiler", "por la nafta", "hasta el viernes": hasta el final si el monto ya
    se dijo, o solo hasta el monto si viene después ("para el auto de 100 mil"). Devuelve el
    texto tapado y los tramos que se taparon.
    """
    tramos: list[tuple[int, int]] = []
    desde = 0
    while True:
        m = re.compile(_RX_COLA_FINAL).search(trabajo, desde)
        if not m:
            return trabajo, tramos
        sin_fechas = _tapar_todo(_RX_FECHA, trabajo)
        fin = m.end()
        if not re.search(_RX_MONTO, sin_fechas[:m.start()]):
            # "para 2 motos de 100 mil", "para un Gol 2015 de 3 millones": manda el que dice "mil",
            # "$" o la moneda; si ninguno lo dice, el primero que no sea un número chico
            montos = list(re.finditer(_RX_MONTO, sin_fechas[m.start():]))
            claros = [x for x in montos if not re.fullmatch(r"\d+(?:[.,]\d+)*", x.group(0).strip())]
            pelados = [x for x in montos if not re.fullmatch(r"\d{1,2}", x.group(0).strip())]
            if claros or pelados:
                fin = m.start() + (claros or pelados)[0].start()
        tramos.append((m.start(), fin))
        trabajo = _tapar(trabajo, m.start(), fin)
        desde = fin


def _palabras_de_cuenta(original: str, trabajo: str, tramos: list[tuple[int, int]]) -> list[str]:
    """De lo tapado, lo que puede nombrar la cuenta: "por el Galicia", "para la nafta desde Ualá"."""
    for inicio, fin in tramos:
        m = re.search(r"\b(?:por|desde|con)\s", trabajo[inicio:fin])
        if m:
            desde = inicio + m.start()
            return [
                original[desde + p.start():desde + p.end()].strip(" ,.")
                for p in re.finditer(r"\S+", trabajo[desde:fin])
            ]
    return []


def leer_pedido(texto: str, hoy: date) -> Optional[PedidoDeuda]:
    """Interpreta el mensaje; None si no es un pedido de deudas."""
    original, norm = _alineado(texto)
    if not norm or len(norm) > 160:
        return None
    norm = _tapar_todo(_RX_Y_PICO, norm)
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
    # Frases negadas ("no me devolvió", "todavía no me pagó", "nunca me devolvió"); "ya no" no niega
    if re.search(r"(?<!\bya )\b(?:no|nunca|jamas)\s+$", norm[:verbo.start()]):
        return None

    presto = re.search(_RX_PRESTO_ALGO, norm)
    if presto and not re.search(_RX_ALGO_ES_PLATA, presto.group("algo").strip(" ,.")):
        # Sin "a Juan" antes, lo que sigue es quién lo prestó ("... que me había prestado Juan")
        if re.search(r"\b(?:a|al)\s+[a-z]", norm[:presto.start()]) or re.match(
            r"(?:el|la|los|las|un|una|unos|unas|su|sus)\s", presto.group("algo")
        ):
            return None

    prefijo = re.sub(_RX_FECHA, " ", norm[:verbo.start()])
    prefijo = re.sub(_RX_RELLENO_INICIO, "", prefijo.lstrip()).strip(" ,")
    if accion in ("prestamo", "adelanto"):
        if prefijo:
            return None
    elif prefijo and (
        re.search(r"\d", prefijo) or len(prefijo.split()) > PALABRAS_MAXIMAS_PERSONA + 1
    ):
        return None

    trabajo = _tapar(norm, verbo.start(), verbo.end())
    pedido = PedidoDeuda(accion=accion)

    if accion == "prestamo" or (
        accion == "debes_persona" and re.search(r"\b(?:banco|financiera)\b", trabajo)
    ):
        m_cuotas = re.search(_RX_CUOTAS, trabajo)
        if m_cuotas:
            pedido.cuotas = int(m_cuotas.group("n") or m_cuotas.group("n2"))
            if m_cuotas.group("cuota"):
                pedido.cuota, _ = _monto_y_moneda(m_cuotas.group("cuota"))
            trabajo = _tapar(trabajo, m_cuotas.start(), m_cuotas.end())
            if not 1 <= pedido.cuotas <= CUOTAS_MAXIMAS:
                return None

    # Tapar colas finales antes de buscar fecha y persona (la fecha en la cola no es del préstamo)
    antes_de_tapar = trabajo
    trabajo, tramos = _tapar_colas(trabajo)
    pedido.palabras_cola = _palabras_de_cuenta(original, antes_de_tapar, tramos)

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
    inicio_monto = m_monto.start()
    m_det = re.search(r"\b(?:los|las|esos|esas|unos|unas)\s+$", trabajo[:inicio_monto])
    if m_det:
        inicio_monto = m_det.start()
    trabajo = _tapar(trabajo, inicio_monto, m_monto.end())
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
        pedido.lugar = _limpiar_lugar(" ".join(pedido.palabras_resto)) or None
        return pedido
    pedido.persona = _limpiar_persona(" ".join(pedido.palabras_resto)) or None
    if accion == "debes_persona" and pedido.persona:
        sin_art = re.sub(r"^(?:el|la|un|una)\s+", "", _plano(pedido.persona))
        if sin_art.split()[0] in ("banco", "financiera"):
            pedido.accion = "prestamo"
            pedido.lugar = None if sin_art == "banco" else re.sub(
                r"(?i)^(?:el|la|un|una)\s+", "", pedido.persona
            )
            pedido.persona = None
            return pedido
    if not _persona_aceptable(pedido.persona):
        return None
    if accion == "devolver" and re.search(_RX_NO_ES_ACREEDOR, _plano(pedido.persona)):
        return None
    if accion == "cobrar":
        sin_art = re.sub(r"^(?:el|la|los|las|un|una|mi)\s+", "", _plano(pedido.persona))
        if re.split(r" (?:de|del) ", sin_art)[0] in _COMERCIOS_REINTEGRO:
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
                antes = palabras[:i - 1]
                while len(antes) > 1 and _plano(antes[-1]) in _PREPOSICIONES_CUENTA:
                    antes = antes[:-1]  # "a Ana desde el Galicia": el nombre es "Ana"
                return _limpiar_persona(" ".join(antes)), cola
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
