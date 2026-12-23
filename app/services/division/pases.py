"""
Saldos de un grupo y quién le pasa a quién (7.14 D0). Motor puro: sin base, sin fechas, sin IA.

- Saldo de una persona: lo que puso menos lo que le tocaba, más lo que ya le pasó a otros y
  menos lo que le pasaron. Positivo: tiene que recibir. Los saldos de un grupo suman cero.
- Cada moneda se salda aparte (decisión 2A); juntar_en_pesos pasa los dólares a pesos con una
  cotización, si el grupo lo elige.
- Pases: siempre alcanza con uno menos que las personas con saldo. Encontrar la menor cantidad
  es un problema difícil (hay que partir el grupo en la mayor cantidad de subgrupos que se
  compensan solos). Primero se juntan los que se compensan justo de a dos, que nunca empeora el
  resultado; si quedan 12 personas o menos se resuelve exacto en milésimas de segundo y, si
  quedan más, se va del saldo más grande al más chico.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from app.services.division.calculo import Clave, a_centavos, a_pesos, redondear

PERSONAS_EXACTO = 12


@dataclass(frozen=True)
class GastoHecho:
    """Un gasto ya repartido: quién puso la plata y cuánto le tocaba a cada persona."""

    pagos: Mapping[Clave, Decimal]
    partes: Mapping[Clave, Decimal]


@dataclass(frozen=True)
class Pase:
    """Plata que una persona le pasa (o ya le pasó) a otra."""

    de: Clave
    a: Clave
    monto: Decimal


def saldos(
    personas: Sequence[Clave], gastos: Iterable[GastoHecho], pases: Iterable[Pase] = ()
) -> dict[Clave, Decimal]:
    """Saldo de cada persona en una moneda. Positivo: tiene que recibir; suman cero."""
    total = {c: 0 for c in personas}
    for gasto in gastos:
        for clave, monto in gasto.pagos.items():
            total[clave] += a_centavos(monto)
        for clave, monto in gasto.partes.items():
            total[clave] -= a_centavos(monto)
    for pase in pases:
        total[pase.de] += a_centavos(pase.monto)
        total[pase.a] -= a_centavos(pase.monto)
    return {c: a_pesos(v) for c, v in total.items()}


def juntar_en_pesos(
    en_pesos: Mapping[Clave, Decimal], en_dolares: Mapping[Clave, Decimal], cotizacion: Decimal
) -> dict[Clave, Decimal]:
    """Los saldos en dólares pasados a pesos y sumados; siguen sumando cero, sin perder nada."""
    claves = list(dict.fromkeys([*en_pesos, *en_dolares]))
    exactos = {
        c: Fraction(en_pesos.get(c, 0)) * 100
        + Fraction(en_dolares.get(c, 0)) * 100 * Fraction(cotizacion)
        for c in claves
    }
    return {c: a_pesos(v) for c, v in redondear(exactos).items()}


def _subgrupos(posiciones: list[int], todos: list[int]) -> list[list[int]]:
    """
    Parte esas posiciones en la mayor cantidad de subgrupos que suman cero (programación dinámica
    sobre subconjuntos, n por 2 a la n).
    """
    montos = [todos[p] for p in posiciones]
    cantidad = len(montos)
    completo = (1 << cantidad) - 1
    suma = [0] * (completo + 1)
    mejor = [0] * (completo + 1)
    ultimo = [0] * (completo + 1)
    for mascara in range(1, completo + 1):
        bajo = (mascara & -mascara).bit_length() - 1
        suma[mascara] = suma[mascara & (mascara - 1)] + montos[bajo]
        maximo, quien = -1, 0
        for i in range(cantidad):
            if mascara >> i & 1 and mejor[mascara ^ (1 << i)] > maximo:
                maximo, quien = mejor[mascara ^ (1 << i)], i
        mejor[mascara] = maximo + (suma[mascara] == 0)
        ultimo[mascara] = quien
    grupos: list[list[int]] = []
    mascara = completo
    while mascara:
        if suma[mascara] == 0:
            grupos.append([])
        grupos[-1].append(posiciones[ultimo[mascara]])
        mascara ^= 1 << ultimo[mascara]
    return [sorted(g) for g in grupos]


def _de_a_dos(montos: list[int]) -> tuple[list[list[int]], list[int]]:
    """Los que se compensan justo de a dos, y los que quedan."""
    parejas: list[list[int]] = []
    libres: dict[int, list[int]] = {}
    for i, monto in enumerate(montos):
        contrarios = libres.get(-monto)
        if contrarios:
            parejas.append([contrarios.pop(0), i])
        else:
            libres.setdefault(monto, []).append(i)
    return parejas, sorted(i for lista in libres.values() for i in lista)


def _saldar(posiciones: list[int], montos: list[int]) -> list[tuple[int, int, int]]:
    """Del saldo más grande al más chico; como mucho, uno menos que las personas."""
    falta = {i: montos[i] for i in posiciones}
    pases = []
    while any(falta.values()):
        de = min(falta, key=lambda i: (falta[i], i))
        a = min(falta, key=lambda i: (-falta[i], i))
        monto = min(-falta[de], falta[a])
        falta[de] += monto
        falta[a] -= monto
        pases.append((de, a, monto))
    return pases


def pases_minimos(saldos_del_grupo: Mapping[Clave, Decimal]) -> list[Pase]:
    """
    Quién le pasa a quién para que todos queden en cero, con la menor cantidad de pases. El
    resultado es siempre el mismo para los mismos saldos. Primero, los pases más grandes.
    """
    centavos = {c: a_centavos(v) for c, v in saldos_del_grupo.items()}
    claves = [c for c, v in centavos.items() if v]
    montos = [centavos[c] for c in claves]
    if sum(montos):
        raise ValueError("Los saldos de un grupo tienen que sumar cero")
    grupos, resto = _de_a_dos(montos)
    grupos += _subgrupos(resto, montos) if len(resto) <= PERSONAS_EXACTO else [resto]
    pases = [pase for grupo in grupos for pase in _saldar(grupo, montos)]
    pases.sort(key=lambda p: (-p[2], p[0], p[1]))
    return [Pase(de=claves[de], a=claves[a], monto=a_pesos(monto)) for de, a, monto in pases]
