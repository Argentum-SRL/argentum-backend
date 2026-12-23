"""
Calculadora rápida para dividir un gasto sin grupo (7.14 D0): una cena, un asado, un regalo.

Recibe lo que la persona sabe (quiénes, quién puso cuánto, qué consumió cada uno, la propina) y
devuelve cuánto le toca a cada uno y quién le pasa a quién. No guarda nada.

El total es lo que se pagó, con propina, cubierto y envío. Si no viene, sale de lo que puso
cada persona y, si nadie puso, de la cuenta (o de los consumos o montos) más los extras.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from app.core.division import FORMA_HABITUAL, FormaExtra, ModoReparto, TipoExtra
from app.services.division import errores
from app.services.division.calculo import (
    CENTAVO,
    CERO,
    Consumo,
    Extra,
    Persona,
    repartir,
)
from app.services.division.errores import ErrorDivision
from app.services.division.pases import GastoHecho, pases_minimos, saldos
from app.utils.nombres import clave_de_persona


@dataclass(frozen=True)
class PersonaIn:
    """Una persona de la cuenta. valor: ajuste, partes, porcentaje o monto, según el modo."""

    nombre: str
    puso: Decimal = CERO
    peso: Decimal = Decimal("1")
    valor: Optional[Decimal] = None
    no_paga: bool = False


@dataclass(frozen=True)
class ConsumoIn:
    """Algo que se pidió y los nombres de quienes lo consumieron (ninguno: todos)."""

    monto: Decimal
    consumen: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtraIn:
    """Propina, cubierto, envío u otro. Sin forma, la de costumbre."""

    tipo: TipoExtra
    monto: Decimal
    forma: Optional[FormaExtra] = None


@dataclass(frozen=True)
class CuentaIn:
    """Todo lo que la persona sabe de la cuenta."""

    personas: Sequence[PersonaIn]
    modo: ModoReparto = ModoReparto.IGUALES
    total: Optional[Decimal] = None
    cuenta: Optional[Decimal] = None
    propina_porcentaje: Optional[Decimal] = None
    consumos: Sequence[ConsumoIn] = ()
    extras: Sequence[ExtraIn] = ()


@dataclass(frozen=True)
class ParteOut:
    nombre: str
    parte: Decimal
    puso: Decimal
    saldo: Decimal


@dataclass(frozen=True)
class PaseOut:
    de: str
    a: str
    monto: Decimal


@dataclass(frozen=True)
class CuentaOut:
    """Cómo queda. diferencia: lo que los consumos no llegaban a sumar (o sumaban de más)."""

    total: Decimal
    propina: Decimal
    diferencia: Decimal
    partes: list[ParteOut]
    pases: list[PaseOut]


def _personas(datos: CuentaIn) -> dict[str, PersonaIn]:
    """Las personas por su clave; ninguna sin nombre ni dos veces."""
    if len(datos.personas) < 2:
        raise ErrorDivision(errores.FALTAN_PERSONAS)
    personas: dict[str, PersonaIn] = {}
    for persona in datos.personas:
        clave = clave_de_persona(persona.nombre)
        if not clave:
            raise ErrorDivision(errores.FALTA_NOMBRE)
        if clave in personas:
            raise ErrorDivision(errores.PERSONA_REPETIDA)
        if persona.puso < 0:
            raise ErrorDivision(errores.MONTO_NEGATIVO)
        personas[clave] = persona
    return personas


def _cuenta_sin_extras(datos: CuentaIn) -> Optional[Decimal]:
    """Lo que dio la cuenta sin propina ni extras, si se sabe."""
    if datos.cuenta is not None:
        return datos.cuenta
    if datos.modo == ModoReparto.ITEMS and datos.consumos:
        return sum((c.monto for c in datos.consumos), CERO)
    montos = [p.valor for p in datos.personas]
    if datos.modo == ModoReparto.MONTOS and None not in montos:
        return sum(montos, CERO)
    return None


def _total_y_propina(datos: CuentaIn, puesto: Decimal) -> tuple[Decimal, Decimal]:
    """El total pagado y la propina por porcentaje (sobre la cuenta, sin los otros extras)."""
    fijos = sum((e.monto for e in datos.extras), CERO)
    porcentaje = (datos.propina_porcentaje or CERO) / 100
    cuenta = _cuenta_sin_extras(datos)
    total = datos.total if datos.total is not None else (puesto or None)
    if cuenta is not None:
        propina = (cuenta * porcentaje).quantize(CENTAVO, rounding=ROUND_HALF_UP)
        if total is None or (datos.cuenta is not None and datos.total is None):
            total = cuenta + propina + fijos
    elif total is None:
        raise ErrorDivision(errores.FALTA_TOTAL)
    else:
        sin_propina = (total - fijos) / (1 + porcentaje)
        propina = (total - fijos - sin_propina).quantize(CENTAVO, rounding=ROUND_HALF_UP)
    if total <= 0:
        raise ErrorDivision(errores.TOTAL_CERO)
    if puesto and puesto != total:
        raise ErrorDivision(errores.PAGOS_NO_SUMAN)
    return total.quantize(CENTAVO), max(propina, CERO)


def dividir_cuenta(datos: CuentaIn) -> CuentaOut:
    """Cuánto le toca a cada persona y quién le pasa a quién. No guarda nada."""
    personas = _personas(datos)
    puesto = sum((p.puso for p in personas.values()), CERO)
    total, propina = _total_y_propina(datos, puesto)
    extras = [Extra(e.monto, e.forma or FORMA_HABITUAL[e.tipo]) for e in datos.extras]
    if propina:
        extras.append(Extra(propina, FORMA_HABITUAL[TipoExtra.PROPINA]))
    consumos = []
    for consumo in datos.consumos:
        quienes = dict.fromkeys(clave_de_persona(n) for n in consumo.consumen)
        if any(c not in personas for c in quienes):
            raise ErrorDivision(errores.PERSONA_NO_ESTA)
        consumos.append(Consumo(consumo.monto, {c: personas[c].peso for c in quienes}))

    reparto = repartir(
        total,
        [Persona(c, p.peso, p.no_paga) for c, p in personas.items()],
        modo=datos.modo,
        valores={c: p.valor for c, p in personas.items()},
        consumos=consumos,
        extras=extras,
    )
    # Si nadie dijo quién puso, solo se sabe cuánto le toca a cada uno.
    pagos = {c: p.puso for c, p in personas.items()} if puesto else dict(reparto.partes)
    del_grupo = saldos(list(personas), [GastoHecho(pagos, reparto.partes)])
    nombres = {c: " ".join(p.nombre.split()) for c, p in personas.items()}
    return CuentaOut(
        total=total,
        propina=propina,
        diferencia=reparto.diferencia,
        partes=[
            ParteOut(nombres[c], reparto.partes[c], p.puso.quantize(CENTAVO), del_grupo[c])
            for c, p in personas.items()
        ],
        pases=[PaseOut(nombres[p.de], nombres[p.a], p.monto) for p in pases_minimos(del_grupo)],
    )
