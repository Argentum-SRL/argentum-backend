"""
Cuántas cuotas dice un mensaje que corrige una compra ("no, eran 6 cuotas", "eran 6 cuotas de 15000").
Un número de cuotas nunca es el monto. Funciones puras, sin IA ni base.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from app.core.jerga import sufijo_multiplicador_rx
from app.routers.whatsapp.parsers import _parsear_monto_argentino

NUMEROS = {
    "un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7,
    "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12, "quince": 15, "dieciocho": 18, "veinticuatro": 24,
}
_NUM = rf"(?:\d{{1,2}}(?![\d.,/]*\d)|{'|'.join(NUMEROS)})"
_MONTO = rf"\$?\s*\d+(?:[.,]\d+)*(?:\s*{sufijo_multiplicador_rx()}\b)?"
_CUOTAS = r"(?:cuotas?|cuotitas|pagos)"
_NO = r"\b(?:no|ni)\s+(?:(?:eran?|fue|fueron|son|es|en|de|a)\s+)*"
_RX_HABLA = re.compile(
    rf"(?<![\w.,/$]){_NUM}\s*{_CUOTAS}\b|\b(?:sin|un\s+solo|un|1)\s+(?:cuotas|pago)\b"
    r"|\bno\s+(?:(?:es|era|fue|son|eran)\s+)?en\s+cuotas\b"
)
# "6 cuotas", "en 6 cuotas de 15000", "6 pagos sin interés de 15 mil"
_RX_CUOTAS = re.compile(
    rf"(?:\b(?:en|a|de)\s+)?(?<![\w.,/$])({_NUM})\s*{_CUOTAS}\b(?:\s+(?:sin\s+interes|fijas?|iguales))?"
    rf"(?:\s+de\s+({_MONTO}))?"
)
_RX_UN_PAGO = re.compile(
    r"\b(?:en\s+)?(?:(?:un|1)\s+(?:solo\s+)?pago|sin\s+cuotas)\b"
    r"|\bno\s+(?:(?:es|era|fue|son|eran)\s+)?en\s+cuotas\b"
)
# "no eran 3 cuotas, eran 6": el 6 también son cuotas
_RX_SUELTO = re.compile(rf"(?:\b(?:eran?|son|fueron|sino|en|de)\s+)?(?<![\w.,/$])({_NUM})(?=\s*(?:$|[,.;]|no\b))")


@dataclass(frozen=True)
class CuotasDichas:
    cantidad: int | None  # None: habla de cuotas y no queda claro cuántas
    monto_cuota: Decimal | None
    resto: str  # el mensaje sin la parte de las cuotas


def _numero(texto: str) -> int:
    return NUMEROS.get(texto) or int(texto)


def cuotas_dichas(norm: str) -> CuotasDichas | None:
    """Las cuotas que dice el mensaje normalizado, o None si no habla de una cantidad de cuotas."""
    if not _RX_HABLA.search(norm):
        return None
    hay_suelto = bool(re.search(rf"{_NO}{_NUM}\b", norm)) or bool(re.search(rf"\b{_NUM}\s+no\s+", norm))
    resto = re.sub(rf"{_NO}{_NUM}\b(?:\s*{_CUOTAS}\b)?", " , ", norm)
    halladas: list[tuple[int, Decimal | None]] = []

    def tomar(m: re.Match) -> str:
        monto = m.group(2) if m.re.groups > 1 else None
        halladas.append((_numero(m.group(1)), _parsear_monto_argentino(monto.strip()) if monto else None))
        return " "

    if _RX_UN_PAGO.search(resto):
        halladas.append((1, None))
        resto = _RX_UN_PAGO.sub(" ", resto)
    resto = _RX_CUOTAS.sub(tomar, resto)
    if hay_suelto and not halladas:
        resto = _RX_SUELTO.sub(tomar, resto)
    cantidades = {c for c, _ in halladas}
    resto = " ".join(resto.split())
    if len(cantidades) != 1:
        return CuotasDichas(None, None, resto)
    montos = [m for _, m in halladas if m is not None]
    return CuotasDichas(cantidades.pop(), montos[-1] if montos else None, resto)
