"""
Cuándo un mensaje dice que se pagó con una tarjeta de crédito propia.

"Tarjeta" y "crédito" aparecen en muchas cosas que no son una forma de pago (la tarjeta SUBE, el
crédito del celular, una tarjeta de regalo, "se me acreditó el sueldo"): solo cuentan como pago con
una preposición adelante ("con la tarjeta", "a crédito") o sueltas al final de una parte de la frase.
"""
from __future__ import annotations

import re

from app.core.entidades import ALIAS_ENTIDADES
from app.models.tarjeta_credito import TarjetaCredito
from app.routers.whatsapp.resolvers_cascada import FORMAS_GENERICAS_TARJETA, construir_alias_tarjeta
from app.utils.texto import normalizar_texto

RX_DEBITO = re.compile(r"\b(?:(?:visa|mastercard|master|cabal|tarjeta)\s+)*(?:de\s+)?debito\b")

# Lo que se nombra igual que una tarjeta de crédito y es otra cosa
_NO_ES_TARJETA = re.compile(
    r"\btarjetas\s+(?:de|del|para)\s+(?!credito\b|siempre\b|banco\b)\w+|\btarjetas\b(?!\s+(?:de|del)\s+(?:credito|siempre|banco)\b)"
    r"|\b(?:tarjeta|tarje|credi|credito)\s+(?:(?:de|del|para|al)\s+(?!credito\b|siempre\b|banco\b)\w+"
    r"|sube\b|gift\b|regalo\b|prepaga\b|prepago\b|pre\s*paga\b|virtual\s+de\b|alimentar\b|telefonic\w+|grafica\b|sd\b|"
    r"personal\b|hipotecario\b|prendario\b|uva\b|fiscal\b|que\b)"
    r"|\b(?:la\s+)?(?:pre)paga\b"
    r"|\b(?:mercado|merca)\s*credito\b"
    r"|\bvisa\s+(?:del?\s+(?:pasaporte|turista|turismo|trabajo|estudi\w+|estados\s+unidos)|para\b|americana\b)"
    r"|\b(?:tramite|turno|cita|embajada)\s+(?:de|para)\s+(?:la\s+)?visa\b"
    r"|\bmaster\s*class\b|\bmaster\s+(?:en|de)\b|\bamerican\s+bar\b"
    r"|\b(?:una|de|la|mi|en)\s+visita\b"
    r"|\b(?:jugos?|kilos?|kg|torta|gaseosa|licuado|mermelada|exprimido|helado|budin|cajon)\s+(?:de\s+)?naranja\b"
)
# ... salvo que diga que pagó así: "con la visa para el cumple", "con la tarjeta que siempre uso"
_DICE_QUE_PAGO = re.compile(
    r"\b(?:(?:con|usando|use|usamos|pase|puse)\s+(?:(?:la|las|mi|mis|nuestra)\s+)?(?:(?:tarjeta\s+)?de\s+)?|a\s+)$"
)
_PUEDE_SER_PAGO = re.compile(
    r"(?:(?:tarjeta|tarje|visa)\s+(?:para|al|que)\b|tarjetas\b(?!\s+(?:de|del|para)\s+\w+)|credito\s+(?:que\b|para\b(?!\s+(?:(?:el|la|mi)\s+)?(?:celu|tele|linea)))"
    r"|(?:tarjeta|visa)\s+(?:del|de\s+la|de)\s+(?:trabajo|laburo|empresa|oficina)\b)"
)
# "la tarjeta mercado pago", "la tarjeta de ualá": son de una billetera, no una de las cargadas
_ENTIDADES = "|".join(sorted((re.escape(a) for a in ALIAS_ENTIDADES if len(a) > 2), key=len, reverse=True))
_TARJETA_DE_OTRA_ENTIDAD = re.compile(rf"\b(?:tarjeta|tarje)\s+(?:(?:de|del)\s+)?(?:{_ENTIDADES})(?!\w)")

_PAGO = r"(?:con|a|en|por|usando|use|pase|puse)"
_FORMA_DE_PAGO = re.compile(
    rf"\b{_PAGO}\s+(?:(?:la|mi)\s+)?(?:tarjeta|tarje|credi)\b"
    r"|\b(?:con|usando|use|pase|puse)\s+(?:las|mis)\s+tarjetas\b"
    rf"|\b{_PAGO}\s+(?:(?:la|mi)\s+)?(?:tarjeta\s+)?(?:de\s+)?credito\b"
    r"|(?<!pague )(?<!cuota de )(?<!resumen de )\bla\s+de\s+credito\b"
    r"|(?:^|[,;:(]\s*)(?:tarjeta|credito)(?:\s+de\s+credito)?\b"
    # Suelta al final: "5000 super tarjeta"; no "compré una tarjeta" ni "la cuota del crédito"
    r"|(?<!\bla )(?<!\bmi )(?<!\bsu )(?<!\bun )(?<!\bel )(?<!\bal )(?<!\bde )(?<!\buna )(?<!\bdel )(?<!\bpara )"
    r"(?<!carga )(?<!cargue )(?<!cuota )\b(?:tarjeta|tarje|credito|credi)\s*(?=$|[,.;:)])"
)
_NIEGA = (
    r"\b(?:no|ni|sin|nunca|tampoco)\s+(?:(?:es|era|eran|fue|fueron|va|iba|tengo|tenia|use|usaba|uso|pague|compre|gaste|"
    r"la|lo|los|las|se|con|de|desde|a|en|por|mi|una|ninguna|tarjeta)\s+){0,5}?"
)
# "La amex no" niega la Amex; en "la visa no la amex" y "con la visa no con la amex" se niega la segunda
_NEGADA_DESPUES = r"\s*,?\s+(?:no\b(?!\s+(?:se|me|importa|con|la|a|en|mi|una)\b)|(?:ya\s+)?no\s+la\s+(?:tengo|uso|use)\b)"


def limpio(mensaje: str) -> str:
    """El mensaje normalizado, con las partes unidas por "y" separadas ("tarjeta y 7000 ...")."""
    return normalizar_texto(re.sub(r"\s+y\s+", " , ", mensaje, flags=re.IGNORECASE))


def _alias_propios(tarjetas: list[TarjetaCredito]) -> list[str]:
    genericas = {normalizar_texto(g) for g in FORMAS_GENERICAS_TARJETA}
    alias = {a for t in tarjetas for a in construir_alias_tarjeta(t) if a not in genericas}
    return sorted(alias, key=len, reverse=True)


def sin_lo_que_no_es_tarjeta(norm: str, tarjetas: list[TarjetaCredito]) -> str:
    """Saca lo que suena a tarjeta y no lo es, sin tocar el nombre de las tarjetas de la persona."""
    propias = [a for a in _alias_propios(tarjetas) if " " in a]
    rx_propias = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, propias))})(?!\w)") if propias else None

    def borrar(m: re.Match) -> str:
        dicho = m.group(0)
        paga = _PUEDE_SER_PAGO.match(m.string, m.start()) and _DICE_QUE_PAGO.search(m.string[:m.start()])
        return dicho if paga or (rx_propias and rx_propias.search(dicho)) else " "

    return _TARJETA_DE_OTRA_ENTIDAD.sub(borrar, _NO_ES_TARJETA.sub(borrar, norm))


def separar_negadas(norm: str, tarjetas: list[TarjetaCredito]) -> tuple[str, str]:
    """
    (el mensaje sin lo que se negó, lo que se negó): "no era con la amex, era con la visa" habla de
    la Visa. Sirve igual para "la amex no" y "no tengo la amex".
    """
    formas = "|".join(
        re.escape(a) for a in [*_alias_propios(tarjetas), "de credito", "tarjeta", "tarje", "credito"]
    )
    dicha = rf"(?:(?:la|mi|una|tarjeta|de)\s+)*(?:{formas})(?!\w)"
    rx = re.compile(rf"{_NIEGA}{dicha}|(?:\bcon\s+)?(?<!\w){dicha}{_NEGADA_DESPUES}")
    negadas = " , ".join(m.group(0) for m in rx.finditer(norm))
    return (rx.sub(" , ", norm) if negadas else norm), negadas


def dice_con_tarjeta(norm: str) -> bool:
    """True si dice que pagó con tarjeta de crédito sin decir cuál."""
    return bool(_FORMA_DE_PAGO.search(norm))
