"""
Lee en criollo lo demás de deudas que llega por WhatsApp (7.1 T6b), sin IA y sin base:

- Responder a un recordatorio o saldar sin decir el monto: "ya me devolvió", "Juan me pagó
  todo", "ya le devolví a Juan", "ya lo pagué", "saldé la deuda con Juan".
- Perdonar: "le perdono la deuda a Juan", "mi viejo me perdonó la deuda".
- Préstamo: "la cuota del préstamo es de 68 mil", "me debitaron 68 mil de la cuota del
  préstamo", "pagué la cuota 3 del préstamo", "no pude pagar la cuota del préstamo", "cancelé el
  préstamo de Galicia con 400 mil".
- Dividir un gasto: "dividilo con Juan y Ana", "dividí la cena con Juan", "la mitad es de Juan",
  "gasté 60 mil en la cena, dividilo con Juan y Ana", "dividilo con Juan 20 mil y Ana 10 mil".
- "¿Qué era?": "era lo que me debía Juan".
- Anotar una deuda que ya venía, sin mover cuentas: "Juan me debe 20 mil", "le debo 50 mil a mi
  viejo".

Devuelve un PedidoAccion o None (no es de deudas y sigue su camino). Quien lo usa se fija si hay
una deuda de verdad: si no la hay, el mensaje también sigue su camino. Las altas, devoluciones
con monto y consultas están en deudas_texto_wpp. Reglas en docs/reglas/deudas.md (T6b).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from app.core.jerga import sufijo_multiplicador_rx
from app.routers.whatsapp.deudas_texto_wpp import (
    _RX_COLA_DEUDA,
    _RX_DOLARES_SUELTO,
    _RX_FECHA,
    _RX_MONTO,
    _RX_Y_PICO,
    _alineado,
    _limpiar_persona,
    _monto_y_moneda,
    _persona_aceptable,
    _tapar,
)
from app.routers.whatsapp.transferencias_texto import extraer_fecha

LARGO_MAXIMO = 200
PERSONAS_MAXIMAS = 20

YA_COBRE = "ya_cobre"
YA_DEVOLVI = "ya_devolvi"
YA_PAGUE = "ya_pague"
PERDONAR = "perdonar"
ME_PERDONARON = "me_perdonaron"
CUOTA_REAL = "cuota_real"
PAGUE_CUOTA = "pague_cuota"
NO_PAGUE_CUOTA = "no_pague_cuota"
CANCELAR_PRESTAMO = "cancelar_prestamo"
ME_DEBE = "me_debe"
LE_DEBO = "le_debo"
DIVIDIR = "dividir"
DIVIDIR_SIN_NOMBRES = "dividir_sin_nombres"

DE_PRESTAMO = (CUOTA_REAL, PAGUE_CUOTA, NO_PAGUE_CUOTA, CANCELAR_PRESTAMO)


@dataclass
class ParteEscrita:
    """Una persona de un gasto dividido, con su monto si lo dijo."""

    nombre: str
    monto: Optional[Decimal] = None


@dataclass
class PedidoAccion:
    """Lo que entendió el bot del mensaje."""

    accion: str
    persona: Optional[str] = None
    monto: Optional[Decimal] = None
    moneda: Optional[str] = None
    fecha: Optional[date] = None
    lugar: Optional[str] = None
    cuenta: Optional[str] = None  # "desde Santander"
    numero: Optional[int] = None
    nombra_deuda: bool = False  # dijo "la deuda" o "lo que me debe"
    personas: list[ParteEscrita] = field(default_factory=list)
    gasto: Optional[str] = None
    cabeza: Optional[str] = None  # el gasto que viene en el mismo mensaje, para anotarlo antes


_RX_RELLENO = (
    r"\b(?:che|bueno|hola|ey|ah|si|listo|dale|ya|recien|por fin|al final|anota que|anotame que|"
    r"voy a|quiero)\b"
)
_RX_TODO = (
    r"\b(?:(?:toda )?(?:la|mi|su) (?:deuda|plata)|la deuda|deuda|el resto|lo que faltaba|"
    r"(?:todo )?lo que (?:me|le|les) (?:debe|debia|debo|falta|faltaba|presto|preste)|todo)\b"
)


def _nombra_deuda(norm: str) -> bool:
    return re.search(r"\bdeudas?\b|\bme deb(?:e|en|ia|ian)\b|\ble deb(?:o|ia)\b", norm) is not None


def _vaciar(rx: str, texto: str) -> str:
    """Cambia por espacios lo que encuentra (mantiene el largo para recortar del original)."""
    return re.sub(rx, lambda m: " " * len(m.group(0)), texto)


def _resto(original: str, trabajo: str) -> str:
    """Lo que quedó sin tapar, con las tildes y mayúsculas del original."""
    palabras = [original[m.start():m.end()].strip(" ,.;:!") for m in re.finditer(r"\S+", trabajo)]
    return " ".join(p for p in palabras if p)


def _tomar_monto(trabajo: str) -> tuple[Optional[Decimal], str]:
    m = re.search(_RX_MONTO, trabajo)
    if not m:
        return None, trabajo
    monto, _moneda = _monto_y_moneda(m.group(0))
    return (monto if monto and monto > 0 else None), _tapar(trabajo, m.start(), m.end())


# ---------------------------------------------------------------- préstamo

_RX_PRESTAMO = r"\b(?:prestamo|credito) personal\b|\bprestamo\b"
_RX_DEBITO = (
    r"\bme (?:debitaron|debito|debitan|descontaron|desconto|descuentan|sacaron|cobraron|cobran)\b"
)
_RX_ES_DE = r"\b(?:es|son|quedo|sale|salio|viene|vino)(?: (?:de|en))?\b"
_RX_NO_PAGUE = r"\bno (?:la )?(?:pague|pude pagar|llegue a pagar)\b"
_RX_PAGUE = r"\b(?:pague|abone)\b"
_RX_CANCELE = r"\b(?:cancele|salde|liquide|precancele|termine de pagar|pague todo)\b"


def _leer_prestamo(original: str, norm: str) -> Optional[PedidoAccion]:
    if not re.search(_RX_PRESTAMO, norm):
        return None
    trabajo = norm
    numero = None
    cuenta = None
    m_desde = re.search(r"\bdesde (?:la cuenta (?:de |del )?|mi |el |la )?(?P<c>\S.*)$", trabajo)
    if m_desde:
        cuenta = original[m_desde.start("c"):m_desde.end("c")].strip()
        trabajo = _tapar(trabajo, m_desde.start(), m_desde.end())
    m_num = re.search(
        r"\bcuota (?:n(?:umero|ro)?\.? ?)?(\d{1,3})\b"
        rf"(?! {sufijo_multiplicador_rx()}\b)(?![.,]\d)",
        trabajo,
    )
    if m_num:
        numero = int(m_num.group(1))
        trabajo = _tapar(trabajo, m_num.start(1), m_num.end(1))
    hay_cuota = re.search(r"\bcuotas?\b", trabajo) is not None
    monto, trabajo = _tomar_monto(trabajo)
    if re.search(_RX_NO_PAGUE, trabajo) and hay_cuota:
        accion, rx = NO_PAGUE_CUOTA, _RX_NO_PAGUE
    elif re.search(_RX_CANCELE, trabajo) and not hay_cuota:
        accion, rx = CANCELAR_PRESTAMO, _RX_CANCELE
    elif re.search(_RX_DEBITO, trabajo) and monto is not None:
        accion, rx = CUOTA_REAL, _RX_DEBITO
    elif re.search(_RX_PAGUE, trabajo) and hay_cuota:
        accion, rx = PAGUE_CUOTA, _RX_PAGUE
    elif hay_cuota and monto is not None and re.search(_RX_ES_DE, trabajo):
        accion, rx = CUOTA_REAL, _RX_ES_DE
    else:
        return None
    trabajo = _vaciar(rx, trabajo)
    trabajo = _vaciar(_RX_FECHA, trabajo)
    trabajo = _vaciar(r"\b(?:este mes|el mes pasado|mes pasado|hoy|ayer|todavia)\b", trabajo)
    trabajo = _vaciar(_RX_PRESTAMO, trabajo)
    trabajo = _vaciar(r"\b(?:la|el|las|mi|una|un|cuotas?|numero|nro|real|me|ya|del|de|con|en|por)\b",
                      trabajo)
    lugar = _resto(original, trabajo) or None
    if lugar is not None and not _persona_aceptable(lugar):
        return None
    return PedidoAccion(accion=accion, monto=monto, numero=numero, lugar=lugar, cuenta=cuenta)


# ---------------------------------------------------------------- perdonar

_RX_ME_PERDONARON = r"\bme (?:perdono|perdonaron)\b"
_RX_PERDONE = r"\b(?:(?:le|les) )?(?:perdone|perdono|perdonale|perdonales|perdonarles?)\b"


def _leer_perdon(original: str, norm: str) -> Optional[PedidoAccion]:
    for accion, rx in ((ME_PERDONARON, _RX_ME_PERDONARON), (PERDONAR, _RX_PERDONE)):
        m = re.search(rx, norm)
        if not m:
            continue
        trabajo = _tapar(norm, m.start(), m.end())
        monto, trabajo = _tomar_monto(trabajo)
        trabajo = _vaciar(_RX_RELLENO, _vaciar(_RX_TODO, trabajo))
        trabajo = _vaciar(r"\b(?:los|las|unos|unas)\b", trabajo)
        persona = _limpiar_persona(_resto(original, trabajo))
        if not _persona_aceptable(persona):
            return None
        return PedidoAccion(
            accion=accion, persona=persona, monto=monto, nombra_deuda=_nombra_deuda(norm)
        )
    return None


# ---------------------------------------------------------------- saldar sin monto

_RX_YA_PAGUE = (
    r"(?:(?:si|listo|hecho|dale|che) )*(?:(?:ya )?(?:la|lo|las|los) (?:pague|abone)|ya (?:pague|abone)|"
    r"ya esta (?:pago|paga|pagado|pagada))"
)
_RX_ME_PAGO = r"\bme (?:(?:la|lo|las|los) )?(?:devolvio|devolvieron|pago|pagaron)\b"
_RX_SALDO_EL = r"\b(?:me )?(?:saldo|cancelo) (?:la|su) deuda\b"
_RX_LE_DEVOLVI = (
    r"\b(?:se|le|les) (?:(?:la|lo|las|los) )?(?:devolvi|pague)\b|\bdevolvi\b"
)
_RX_SALDE = r"\b(?:salde|cancele) (?:la|mi) deuda\b|\bsalde\b"


def _leer_saldado(original: str, norm: str, hoy: date) -> Optional[PedidoAccion]:
    trabajo = norm
    fecha = None
    m_fecha = re.search(_RX_FECHA, trabajo)
    if m_fecha:
        fecha, _ = extraer_fecha(m_fecha.group(0), hoy)
        trabajo = _tapar(trabajo, m_fecha.start(), m_fecha.end())
    if re.search(r"\d", trabajo):
        return None
    # "no le devolví nada a Juan", "todavía no me pagó": no saldó nada
    if re.search(r"(?<!\bya )\b(?:no|nunca|jamas|tampoco)\b", trabajo):
        return None
    limpio = " ".join(trabajo.replace(",", " ").split())
    if re.fullmatch(_RX_YA_PAGUE, limpio):
        return PedidoAccion(accion=YA_PAGUE, fecha=fecha)
    for accion, rx in (
        (YA_COBRE, _RX_ME_PAGO), (YA_COBRE, _RX_SALDO_EL),
        (YA_DEVOLVI, _RX_SALDE), (YA_DEVOLVI, _RX_LE_DEVOLVI),
    ):
        m = re.search(rx, trabajo)
        if not m:
            continue
        verbo = m.group(0)
        dijo_todo = re.search(_RX_TODO, trabajo) is not None
        con_ya = re.search(r"\bya\b", trabajo) is not None
        resto = _tapar(trabajo, m.start(), m.end())
        resto = _vaciar(_RX_COLA_DEUDA, _vaciar(_RX_RELLENO, _vaciar(_RX_TODO, resto)))
        persona = _limpiar_persona(_resto(original, resto)) or None
        if persona is not None and not _persona_aceptable(persona):
            return None
        # Sin nombre tiene que quedar claro que habla de una deuda ("ya me devolvió")
        con_pronombre = re.search(r"\b(?:me|se|le|les) (?:la|lo|las|los) ", verbo + " ") is not None
        if persona is None and not (con_ya or con_pronombre or dijo_todo):
            return None
        return PedidoAccion(
            accion=accion, persona=persona, fecha=fecha, nombra_deuda=_nombra_deuda(norm)
        )
    return None


# ---------------------------------------------------------------- "Juan me debe 20 mil"

_RX_ME_DEBE = r"\bme (?:debe|deben|esta debiendo)\b"
_RX_LE_DEBO = r"\b(?:(?:le|les) )?(?:debo|estoy debiendo|quede debiendo)\b|\bme fio\b"
_RX_NO_ES_PERSONA = r"\b(?:bancos?|tarjetas?|visa|master|mastercard|amex|cuotas?|prestamo|credito|alquiler)\b"
_NO_PLURAL_COSA = frozenset({
    "los", "las", "mis", "tus", "sus", "unos", "unas", "esos", "esas",
    "mas", "menos", "antes", "despues",
    "euros", "reales", "libras", "soles", "francos", "yenes", "chilenos", "uruguayos",
})


def _leer_debe(original: str, norm: str) -> Optional[PedidoAccion]:
    """Una deuda que ya venía: con quién y cuánto; el "de la cena" del final no hace falta."""
    for accion, rx in ((ME_DEBE, _RX_ME_DEBE), (LE_DEBO, _RX_LE_DEBO)):
        m = re.search(rx, norm)
        if not m:
            continue
        m_monto = re.search(_RX_MONTO, norm[m.end():])
        if not m_monto:
            return None
        monto, moneda = _monto_y_moneda(m_monto.group(0))
        if not monto or monto <= 0:
            return None
        # Un número pelado seguido de una palabra en plural que no es moneda no es plata ("3 birras")
        raw_m = m_monto.group(0).strip()
        if moneda is None and re.fullmatch(r"\d+(?:[.,]\d+)*", raw_m):
            pos_fin = m.end() + m_monto.end()
            m_sig = re.match(r"\s+([a-z]{2,})\b", norm[pos_fin:])
            if m_sig:
                sig = m_sig.group(1)
                orig_sig = original[pos_fin + m_sig.start(1):pos_fin + m_sig.end(1)]
                es_nombre = (
                    not original.isupper() and orig_sig[:1].isupper() and orig_sig[1:].islower()
                )
                if sig.endswith("s") and sig not in _NO_PLURAL_COSA and not es_nombre:
                    return None
        trabajo = _tapar(_tapar(norm, m.start(), m.end()),
                         m.end() + m_monto.start(), m.end() + m_monto.end())
        if re.search(_RX_DOLARES_SUELTO, trabajo):
            moneda = "USD"
            trabajo = _vaciar(_RX_DOLARES_SUELTO, trabajo)
        trabajo = _vaciar(_RX_RELLENO, _vaciar(r"\b(?:todavia|plata|pesos)\b", trabajo))
        antes = _tapar(trabajo, m.start(), len(trabajo))
        if not antes.strip(" ,"):  # "le debo 20 mil a Juan de la cena"
            motivo = re.search(r"(?<=\S)\s+(?:de|del|por)\s", trabajo[m.end():])
            antes = trabajo if not motivo else _tapar(trabajo, m.end() + motivo.start(), len(trabajo))
        persona = _limpiar_persona(_resto(original, antes))
        if not _persona_aceptable(persona) or re.search(r"\d", trabajo):
            return None
        if re.search(_RX_NO_ES_PERSONA, _alineado(persona)[1]):
            return None
        # "debo 20 mil de la luz" no es con una persona: tiene que decir "le", "me fio" o "a Juan"
        if (
            accion == LE_DEBO
            and not re.search(r"\b(?:les?|me fio)\b", m.group(0))
            and not re.search(r"\ba\b", antes)
        ):
            return None
        return PedidoAccion(accion=accion, persona=persona, monto=monto, moneda=moneda)
    return None


# ---------------------------------------------------------------- dividir un gasto

_RX_DIVIDIR = (
    r"(?:dividilo|dividila|dividilos|dividi|divido|dividir|dividimos|dividamos|lo dividi|"
    r"la dividi|lo dividimos|repartilo|repartila|repartilos|reparti|reparto|repartir|repartimos|"
    r"lo reparti|lo repartimos|compartilo|lo comparti)"
)
_RX_A_MEDIAS = r"(?:(?:fue|va|vamos|es|era|pagamos|lo pagamos) )?(?:a medias|mitad y mitad)"
_RX_MITAD_DE = (
    r"(?:la )?mitad (?:es de|era de|le toca a|la (?:pone|paga|puso|pago|debe)|me la debe) (?P<p>.+)"
)
_RX_DEBE_MITAD = r"(?P<p>.+?) (?:me debe|pone|paga|puso|pago) la mitad(?: (?:de|del) (?P<g>.+))?"
_RX_COLECTIVO = r"^(?:mis|mi|unos|unas|los|las|el|la)\s+(?:amig|chic|pib|compañ|companer|grupo|demas|otr)"
_RX_INICIO = r"^(?:(?:che|bueno|y|dale|ah|si|ahora|quiero|podes|anda a)\s*,?\s+)*"
_RX_OBJETO_LIBRE = r"^(?:eso|esto|el gasto|ese gasto|el ultimo(?: gasto)?|lo ultimo|en partes iguales)$"


def _leer_personas(original: str, inicio: int, fin: int, norm: str) -> Optional[list[ParteEscrita]]:
    """'Juan, Ana 10 mil y yo' -> personas (sin vos). None si no son nombres."""
    trozo_n, trozo_o = norm[inicio:fin], original[inicio:fin]
    partes: list[ParteEscrita] = []
    corte = 0
    cortes = [(m.start(), m.end()) for m in re.finditer(r"\s*,\s*(?:y\s+|e\s+)?|\s+(?:y|e)\s+(?!medio|media)", trozo_n)]
    for ini, sig in cortes + [(len(trozo_n), len(trozo_n))]:
        n, o = trozo_n[corte:ini], trozo_o[corte:ini]
        corte = sig
        if not n.strip():
            continue
        monto, n2 = _tomar_monto(n)
        nombre = _limpiar_persona(_resto(o, n2))
        plano = " ".join(n2.split())
        if plano in ("yo", "conmigo", "mi"):
            continue
        if re.search(_RX_COLECTIVO, plano) or not _persona_aceptable(nombre):
            return None
        partes.append(ParteEscrita(nombre=nombre, monto=monto))
    if not partes or len(partes) > PERSONAS_MAXIMAS:
        return None
    return partes


def _pedido_dividir(
    original: str, norm: str, ini: int, fin: int, gasto: Optional[str], cabeza: Optional[str]
) -> PedidoAccion:
    personas = _leer_personas(original, ini, fin, norm)
    if personas is None:
        return PedidoAccion(accion=DIVIDIR_SIN_NOMBRES, gasto=gasto)
    return PedidoAccion(accion=DIVIDIR, personas=personas, gasto=gasto, cabeza=cabeza)


def _objeto(original: str, norm: str, ini: int, fin: int) -> Optional[str]:
    """El gasto nombrado ("la cena"); None si es el último ("eso")."""
    n = " ".join(norm[ini:fin].split())
    n = re.sub(r"\s*(?:en partes iguales|a medias)$", "", n)
    if not n or re.fullmatch(_RX_OBJETO_LIBRE, n):
        return None
    texto = " ".join(original[ini:fin].split())
    texto = re.sub(r"(?i)\s*(?:en partes iguales|a medias)$", "", texto)
    texto = re.sub(r"(?i)^(?:el gasto (?:de la|del|de) |los gastos (?:de la|del|de) )", "", texto)
    return _limpiar_persona(texto) or None


def leer_dividir(original: str, norm: str) -> Optional[PedidoAccion]:
    """Pedido de dividir un gasto con otras personas."""
    base = len(re.match(_RX_INICIO, norm).group(0))
    # "dividilo con Juan y Ana", "dividí la cena entre Juan, Ana y yo"
    m = re.match(rf"{_RX_DIVIDIR}\b(?P<obj>.*?)\s*\b(?:con|entre)\s+(?P<p>.+)$", norm[base:])
    if m:
        ini, fin = base + m.start("obj"), base + m.end("obj")
        monto, sin_monto = _tomar_monto(norm[ini:fin])
        if monto is None:
            gasto = _objeto(original, norm, ini, fin)
        else:  # "dividí los 60 mil de la cena con Juan"
            texto = _resto(original[ini:fin], _vaciar(r"\b(?:los|unos)\b", sin_monto))
            gasto = _limpiar_persona(texto) or None
        pedido = _pedido_dividir(original, norm, base + m.start("p"), base + m.end("p"), gasto, None)
        pedido.monto = monto
        return pedido
    m = re.match(rf"{_RX_A_MEDIAS}\s+con\s+(?P<p>.+)$", norm[base:])
    if m:
        return _pedido_dividir(original, norm, base + m.start("p"), base + m.end("p"), None, None)
    m = re.match(rf"{_RX_MITAD_DE}$", norm[base:])
    if m:
        pedido = _pedido_dividir(original, norm, base + m.start("p"), base + m.end("p"), None, None)
        # "la mitad es de Juan y Ana" no dice cuánto pone cada uno
        return pedido if len(pedido.personas) == 1 else PedidoAccion(accion=DIVIDIR_SIN_NOMBRES)
    if re.fullmatch(r"(?:dividilo|dividila|repartilo|repartila)(?: en partes iguales)?", norm[base:]):
        return PedidoAccion(accion=DIVIDIR_SIN_NOMBRES)
    # "gasté 60 mil en la cena, dividilo con Juan y Ana"
    m = re.match(
        rf"(?P<h>.*\d.*?)\s*[,.;]?\s+(?:y\s+)?(?:{_RX_DIVIDIR}|{_RX_A_MEDIAS})\s+(?:con|entre)\s+"
        r"(?P<p>.+)$",
        norm,
    )
    if m:
        cabeza = original[m.start("h"):m.end("h")].strip(" ,.;")
        return _pedido_dividir(original, norm, m.start("p"), m.end("p"), None, cabeza)
    m = re.match(rf"{_RX_DEBE_MITAD}$", norm[base:])
    if m and not re.search(r"\d", norm):
        gasto = None
        if m.group("g"):
            gasto = _objeto(original, norm, base + m.start("g"), base + m.end("g"))
        return _pedido_dividir(original, norm, base + m.start("p"), base + m.end("p"), gasto, None)
    return None


# ---------------------------------------------------------------- "¿Qué era?"


def leer_me_debia(texto: str) -> Optional[tuple[Optional[str]]]:
    """"era lo que me debía Juan" -> ("Juan",); "me lo debían" -> (None,); si no, None."""
    original, norm = _alineado(texto)
    if not norm or len(norm) > 90 or "?" in norm or re.search(r"\d", norm):
        return None
    m = re.search(r"\bme (?:(?:la|lo|las|los) )?debian?\b|\bque (?:(?:le|les) )?(?:habia prestado|preste)\b",
                  norm)
    if not m:
        return None
    trabajo = _tapar(norm, m.start(), m.end())
    trabajo = _vaciar(r"\b(?:no|era|eran|es|son|fue|lo|que|plata|una|deuda|esa|eso|si)\b", trabajo)
    persona = _limpiar_persona(_resto(original, trabajo)) or None
    if persona is not None and not _persona_aceptable(persona):
        return None
    return (persona,)


def leer_accion(texto: str, hoy: date) -> Optional[PedidoAccion]:
    """Interpreta el mensaje; None si no es una de estas acciones."""
    original, norm = _alineado(texto)
    original = original.rstrip(" .!")
    norm = _vaciar(_RX_Y_PICO, norm[:len(original)])
    if not norm or len(norm) > LARGO_MAXIMO or "?" in norm:
        return None
    dividir = leer_dividir(original, norm)
    if dividir is not None:
        return dividir
    if re.search(_RX_PRESTAMO, norm):
        return _leer_prestamo(original, norm)
    debe = _leer_debe(original, norm)
    if debe is not None:
        return debe
    return _leer_perdon(original, norm) or _leer_saldado(original, norm, hoy)
