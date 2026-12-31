"""
Cuánto le toca a cada persona de un gasto (7.14 D0). Motor puro: sin base, sin fechas, sin IA.

Un gasto tiene un total (todo lo que se pagó) y se arma en dos partes:
- los extras (propina, cubierto, envío, otro), que se reparten entre todos en partes iguales o
  según lo que le tocó a cada uno;
- lo demás, según el modo: partes iguales (con ajustes de más o de menos por persona), partes
  (dos porciones para uno, una para otro), porcentaje, montos a mano (los vacíos se reparten lo
  que falta) o por consumo (cada consumo entre quienes lo consumieron).
Quien está invitado (no_paga) no pone nada: su parte la ponen los demás.

Todo se calcula con fracciones exactas y se redondea una sola vez, al final, por restos mayores
(Hamilton): la suma da siempre el total, nadie queda a más de un centavo de su parte exacta y a
quien le toca 0 le queda 0. Si dos restos empatan, el centavo le toca al siguiente en la lista
desde "turno", que cambia de un gasto a otro para que no le toque siempre a la misma persona.
"""
from __future__ import annotations

from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Optional

from app.core.division import FormaExtra, ModoReparto
from app.services.division import errores
from app.services.division.errores import ErrorDivision

CERO = Decimal("0")
CENTAVO = Decimal("0.01")
# Tres personas con 33,3% o siete con 14,3% suman 99,9 y 100,1: se toma como 100.
TOLERANCIA_PORCENTAJE = Decimal("0.1")
# Una cerveza entre tres es 0,33 cada uno y suma 0,99: se toma como entera.
TOLERANCIA_UNIDADES = Fraction(5, 100)

Clave = Hashable


@dataclass(frozen=True)
class Persona:
    """Alguien del gasto. Peso: 1 una persona, 2 una pareja, 0,5 un chico."""

    clave: Clave
    peso: Decimal = Decimal("1")
    no_paga: bool = False


@dataclass(frozen=True)
class Consumo:
    """
    Algo que se pidió y quiénes lo consumieron (clave → peso). Vacío: entre todos.
    Con unidades, el peso de cada uno es cuántas tomó y lo que falta sigue la regla de lo que
    nadie marcó.
    """

    monto: Decimal
    consumen: Mapping[Clave, Decimal] = field(default_factory=dict)
    unidades: Optional[int] = None


@dataclass(frozen=True)
class Extra:
    """Propina, cubierto, envío u otro, con su forma de repartirse."""

    monto: Decimal
    forma: FormaExtra


@dataclass(frozen=True)
class Reparto:
    """Lo que le toca a cada persona. diferencia: lo que faltaba o sobraba en los consumos."""

    partes: dict[Clave, Decimal]
    diferencia: Decimal = CERO


def a_centavos(monto: Decimal) -> int:
    """Pesos a centavos enteros."""
    return int((Decimal(monto) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def a_pesos(centavos: int) -> Decimal:
    """Centavos enteros a pesos con dos decimales."""
    return (Decimal(centavos) / 100).quantize(CENTAVO)


def redondear(exactas: Mapping[Clave, Fraction], turno: int = 0) -> dict[Clave, int]:
    """
    Reparte los centavos por restos mayores. Las partes exactas (en centavos) suman un entero y
    pueden ser negativas (saldos). Se baja cada una al entero de abajo y los centavos que
    faltan van, de a uno, a los restos más grandes; los empates, desde "turno" en adelante.
    """
    claves = list(exactas)
    base = {c: exactas[c].numerator // exactas[c].denominator for c in claves}
    total = sum(exactas.values(), Fraction(0))
    if total.denominator != 1:
        raise ValueError("Las partes exactas tienen que sumar centavos enteros")
    faltan = total.numerator - sum(base.values())
    cantidad = len(claves)
    orden = sorted(
        range(cantidad),
        key=lambda i: (base[claves[i]] - exactas[claves[i]], (i - turno) % cantidad),
    )
    for i in orden[:faltan]:
        base[claves[i]] += 1
    return base


def _por_peso(monto: Fraction, pesos: Mapping[Clave, Fraction]) -> dict[Clave, Fraction]:
    """Reparte un monto según el peso de cada persona."""
    suma = sum(pesos.values(), Fraction(0))
    return {c: monto * p / suma for c, p in pesos.items()}


def _iguales(base: Fraction, pesos: dict, valores: Mapping[Clave, Optional[Decimal]]) -> dict:
    """Partes iguales (por peso) más el ajuste de cada persona: "Hannah tomó dos tragos más"."""
    ajustes = {c: Fraction(valores.get(c) or CERO) * 100 for c in pesos}
    comun = base - sum(ajustes.values(), Fraction(0))
    partes = {c: v + ajustes[c] for c, v in _por_peso(comun, pesos).items()}
    if comun < 0 or any(v < 0 for v in partes.values()):
        raise ErrorDivision(errores.AJUSTES_DE_MAS)
    return partes


def _partes(base: Fraction, pesos: dict, valores: Mapping[Clave, Optional[Decimal]]) -> dict:
    """Partes por persona; quien no tiene, cuenta con su peso. 0: no participa."""
    propias = {
        c: pesos[c] if valores.get(c) is None else Fraction(valores[c]) for c in pesos
    }
    if any(p < 0 for p in propias.values()):
        raise ErrorDivision(errores.MONTO_NEGATIVO)
    if not any(propias.values()):
        raise ErrorDivision(errores.PARTES_CERO)
    return _por_peso(base, propias)


def _porcentaje(base: Fraction, pesos: dict, valores: Mapping[Clave, Optional[Decimal]]) -> dict:
    """Porcentaje por persona; tienen que sumar 100 (con la tolerancia de un redondeo)."""
    propios = {c: Fraction(valores.get(c) or CERO) for c in pesos}
    if any(p < 0 for p in propios.values()):
        raise ErrorDivision(errores.MONTO_NEGATIVO)
    if abs(sum(propios.values(), Fraction(0)) - 100) > Fraction(TOLERANCIA_PORCENTAJE):
        raise ErrorDivision(errores.PORCENTAJE_NO_SUMA)
    return _por_peso(base, propios)


def _montos(base: Fraction, pesos: dict, valores: Mapping[Clave, Optional[Decimal]]) -> dict:
    """Montos a mano; lo que falta se reparte por peso entre quienes quedaron vacíos."""
    puestos = {c: Fraction(valores[c]) * 100 for c in pesos if valores.get(c) is not None}
    if any(m < 0 for m in puestos.values()):
        raise ErrorDivision(errores.MONTO_NEGATIVO)
    falta = base - sum(puestos.values(), Fraction(0))
    vacios = {c: p for c, p in pesos.items() if c not in puestos}
    if falta < 0 or (falta > 0 and not vacios):
        raise ErrorDivision(errores.MONTOS_NO_SUMAN)
    resto = _por_peso(falta, vacios) if vacios else {}
    return {c: puestos[c] if c in puestos else resto[c] for c in pesos}


def _unidades_sin_marcar(consumo: Consumo) -> Fraction:
    """Unidades que nadie marcó de un consumo ya marcado; negativo si se marcaron de más."""
    if consumo.unidades is None:
        return Fraction(0)
    faltan = consumo.unidades - sum((Fraction(p) for p in consumo.consumen.values()), Fraction(0))
    return Fraction(0) if abs(faltan) <= TOLERANCIA_UNIDADES else faltan


def _items(
    base: Fraction,
    pesos: dict,
    consumos: Sequence[Consumo],
    sin_marcar: Sequence[Clave] = (),
) -> tuple[dict, Fraction]:
    """
    Cada consumo entre quienes lo consumieron. Si los consumos no suman el total, la diferencia
    (impuestos, un descuento, algo que nadie anotó) se reparte según lo que consumió cada uno.
    """
    if not consumos:
        raise ErrorDivision(errores.FALTAN_CONSUMOS)
    if any(c not in pesos for c in sin_marcar):
        raise ErrorDivision(errores.PERSONA_NO_ESTA)
    resto = {c: pesos[c] for c in sin_marcar} if sin_marcar else pesos
    partes = {c: Fraction(0) for c in pesos}
    for consumo in consumos:
        if consumo.monto <= 0:
            raise ErrorDivision(errores.MONTO_NEGATIVO)
        if consumo.unidades is not None and consumo.unidades <= 0:
            raise ErrorDivision(errores.MONTO_NEGATIVO)
        monto_c = Fraction(consumo.monto) * 100
        if not consumo.consumen:
            for c, monto in _por_peso(monto_c, resto).items():
                partes[c] += monto
            continue
        quienes = {c: Fraction(p) for c, p in consumo.consumen.items()}
        if any(c not in pesos for c in quienes):
            raise ErrorDivision(errores.PERSONA_NO_ESTA)
        if any(p <= 0 for p in quienes.values()):
            raise ErrorDivision(errores.MONTO_NEGATIVO)
        faltan = _unidades_sin_marcar(consumo)
        if faltan < 0:
            raise ErrorDivision(errores.UNIDADES_DE_MAS)
        de_nadie = monto_c * faltan / consumo.unidades if faltan else Fraction(0)
        for c, monto in _por_peso(monto_c - de_nadie, quienes).items():
            partes[c] += monto
        if de_nadie:
            for c, monto in _por_peso(de_nadie, resto).items():
                partes[c] += monto
    suma = sum(partes.values(), Fraction(0))
    return {c: v * base / suma for c, v in partes.items()}, base - suma


def lo_sin_marcar(consumos: Sequence[Consumo]) -> tuple[int, Decimal]:
    """Cuántos consumos tienen algo sin marcar y cuánta plata suman (exacto, a centavos al final)."""
    renglones = 0
    plata = Fraction(0)
    for consumo in consumos:
        if not consumo.consumen:
            renglones += 1
            plata += Fraction(consumo.monto)
            continue
        faltan = _unidades_sin_marcar(consumo)
        if faltan > 0:
            renglones += 1
            plata += Fraction(consumo.monto) * faltan / consumo.unidades
    centavos_frac = plata * 100
    entero, resto = divmod(centavos_frac.numerator, centavos_frac.denominator)
    if resto * 2 >= centavos_frac.denominator:
        entero += 1
    return renglones, a_pesos(entero)


def _sumar_extras(partes: dict, pesos: dict, extras: Sequence[Extra]) -> dict:
    """Suma los extras: iguales por peso, o según lo que le tocó a cada persona."""
    suma = sum(partes.values(), Fraction(0))
    iguales = sum((Fraction(e.monto) for e in extras if e.forma == FormaExtra.IGUALES), Fraction(0))
    segun = sum((Fraction(e.monto) for e in extras), Fraction(0)) - iguales
    por_igual = _por_peso(iguales * 100, pesos)
    por_parte = _por_peso(segun * 100, partes if suma else pesos)
    return {c: partes[c] + por_igual[c] + por_parte[c] for c in partes}


def _invitar(partes: dict, personas: Sequence[Persona]) -> dict:
    """Lo de quienes no pagan lo ponen los demás, en partes iguales (por peso)."""
    pagan = {p.clave: Fraction(p.peso) for p in personas if not p.no_paga}
    if not pagan:
        raise ErrorDivision(errores.NADIE_PAGA)
    regalado = sum((partes[p.clave] for p in personas if p.no_paga), Fraction(0))
    regalo = _por_peso(regalado, pagan)
    return {c: v + regalo[c] if c in pagan else Fraction(0) for c, v in partes.items()}


def repartir(
    total: Decimal,
    personas: Sequence[Persona],
    modo: ModoReparto = ModoReparto.IGUALES,
    valores: Optional[Mapping[Clave, Optional[Decimal]]] = None,
    consumos: Sequence[Consumo] = (),
    extras: Sequence[Extra] = (),
    turno: int = 0,
    sin_marcar: Sequence[Clave] = (),
) -> Reparto:
    """
    Cuánto le toca a cada persona de un gasto. valores depende del modo: ajuste, partes,
    porcentaje o monto de cada persona. La suma de las partes da exactamente el total.
    """
    valores = valores or {}
    if total <= 0:
        raise ErrorDivision(errores.TOTAL_CERO)
    if not personas:
        raise ErrorDivision(errores.FALTAN_PERSONAS)
    if any(p.peso <= 0 for p in personas) or any(e.monto < 0 for e in extras):
        raise ErrorDivision(errores.MONTO_NEGATIVO)
    pesos = {p.clave: Fraction(p.peso) for p in personas}
    if len(pesos) != len(personas):
        raise ErrorDivision(errores.PERSONA_REPETIDA)

    base = Fraction(total) * 100 - sum((Fraction(e.monto) * 100 for e in extras), Fraction(0))
    if base < 0:
        raise ErrorDivision(errores.EXTRAS_DE_MAS)
    diferencia = Fraction(0)
    if modo == ModoReparto.ITEMS:
        partes, diferencia = _items(base, pesos, consumos, sin_marcar)
    else:
        por_modo = {
            ModoReparto.IGUALES: _iguales,
            ModoReparto.PARTES: _partes,
            ModoReparto.PORCENTAJE: _porcentaje,
            ModoReparto.MONTOS: _montos,
        }
        partes = por_modo[modo](base, pesos, valores)
    partes = _invitar(_sumar_extras(partes, pesos, extras), personas)
    centavos = redondear(partes, turno)
    return Reparto(
        partes={c: a_pesos(v) for c, v in centavos.items()},
        diferencia=a_pesos(int(diferencia)),
    )
