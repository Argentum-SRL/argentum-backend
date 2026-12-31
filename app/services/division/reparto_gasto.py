"""
Armado y validación del reparto de un gasto de grupo (7.14 D1).

Sin commit ni eventos: valida quiénes pagan, quiénes entran, pesos, consumos y extras, y llama
a repartir() del motor (calculo.py) pasando las personas siempre en el orden del grupo.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
from uuid import UUID

from app.core.division import FORMA_HABITUAL, FormaExtra, ModoReparto, TipoExtra
from app.models.division import ParticipanteDivision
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


@dataclass(frozen=True)
class PagadorEntrada:
    participante_id: UUID
    monto: Optional[Decimal] = None


@dataclass(frozen=True)
class ParteEntrada:
    participante_id: UUID
    peso: Optional[Decimal] = None
    valor: Optional[Decimal] = None
    no_paga: bool = False


@dataclass(frozen=True)
class ConsumoPersonaEntrada:
    participante_id: UUID
    peso: Optional[Decimal] = None


@dataclass(frozen=True)
class ConsumoEntrada:
    monto: Decimal
    descripcion: Optional[str] = None
    consumen: tuple[ConsumoPersonaEntrada, ...] = ()
    unidades: Optional[int] = None


@dataclass(frozen=True)
class ExtraEntrada:
    tipo: TipoExtra
    monto: Decimal
    forma: Optional[FormaExtra] = None
    descripcion: Optional[str] = None


@dataclass(frozen=True)
class ParteCalculada:
    participante_id: UUID
    peso: Decimal
    valor: Optional[Decimal]
    no_paga: bool
    monto: Decimal
    sin_marcar: bool = False


@dataclass(frozen=True)
class ConsumoArmado:
    descripcion: Optional[str]
    monto: Decimal
    consumen: dict[UUID, Decimal]
    unidades: Optional[int] = None


@dataclass(frozen=True)
class ExtraArmado:
    tipo: TipoExtra
    descripcion: Optional[str]
    monto: Decimal
    forma: FormaExtra


@dataclass(frozen=True)
class RepartoArmado:
    pagadores: dict[UUID, Decimal]
    partes: list[ParteCalculada]
    consumos: list[ConsumoArmado]
    extras: list[ExtraArmado]
    diferencia: Decimal


def _limpiar_opcional(texto: Optional[str]) -> Optional[str]:
    if texto is None:
        return None
    limpio = " ".join(texto.split())
    return limpio or None


def _validar_persona(
    por_id: dict[UUID, ParticipanteDivision],
    pid: UUID,
    permitidas_inactivas: set[UUID],
) -> ParticipanteDivision:
    persona = por_id.get(pid)
    if persona is None:
        raise ErrorDivision(errores.NO_EXISTE_PERSONA, 404)
    if not persona.activo and pid not in permitidas_inactivas:
        raise ErrorDivision(errores.PERSONA_SE_FUE)
    return persona


def _armar_pagadores(
    pagadores_in: Sequence[PagadorEntrada],
    total: Decimal,
    por_id: dict[UUID, ParticipanteDivision],
    orden_id: dict[UUID, int],
    permitidas_inactivas: set[UUID],
) -> dict[UUID, Decimal]:
    if not pagadores_in:
        raise ErrorDivision(errores.FALTA_PAGADOR)

    montos: dict[UUID, Optional[Decimal]] = {}
    for pag in pagadores_in:
        if pag.participante_id in montos:
            raise ErrorDivision(errores.PERSONA_DOS_VECES)
        _validar_persona(por_id, pag.participante_id, permitidas_inactivas)
        montos[pag.participante_id] = pag.monto

    if len(pagadores_in) == 1:
        unico_id = pagadores_in[0].participante_id
        valor = total if montos[unico_id] is None else Decimal(montos[unico_id])
        if valor != total:
            raise ErrorDivision(errores.PAGOS_NO_SUMAN)
        return {unico_id: valor.quantize(CENTAVO)}

    if any(m is None for m in montos.values()):
        raise ErrorDivision(errores.PAGOS_NO_SUMAN)
    suma = sum((Decimal(m) for m in montos.values() if m is not None), CERO)
    if suma != total:
        raise ErrorDivision(errores.PAGOS_NO_SUMAN)
    return {
        pid: Decimal(montos[pid]).quantize(CENTAVO)
        for pid in sorted(montos, key=lambda x: orden_id[x])
    }


def _armar_partes(
    partes_in: Sequence[ParteEntrada],
    personas_ordenadas: Sequence[ParticipanteDivision],
    por_id: dict[UUID, ParticipanteDivision],
    permitidas_inactivas: set[UUID],
) -> list[tuple[UUID, Decimal, Optional[Decimal], bool]]:
    if not partes_in:
        return [
            (p.id, Decimal(p.peso).quantize(CENTAVO), None, False)
            for p in personas_ordenadas
            if p.activo and not p.es_pozo
        ]

    por_parte: dict[UUID, tuple[UUID, Decimal, Optional[Decimal], bool]] = {}
    for pt in partes_in:
        if pt.participante_id in por_parte:
            raise ErrorDivision(errores.PERSONA_DOS_VECES)
        persona = _validar_persona(por_id, pt.participante_id, permitidas_inactivas)
        peso = Decimal(persona.peso) if pt.peso is None else Decimal(pt.peso)
        valor = Decimal(pt.valor).quantize(CENTAVO) if pt.valor is not None else None
        por_parte[pt.participante_id] = (
            pt.participante_id,
            peso.quantize(CENTAVO),
            valor,
            pt.no_paga,
        )
    # El motor recibe las personas siempre en el orden del grupo, no en el orden recibido.
    return [por_parte[p.id] for p in personas_ordenadas if p.id in por_parte]


def armar_reparto(
    personas_ordenadas: Sequence[ParticipanteDivision],
    total: Decimal,
    modo: ModoReparto,
    pagadores_in: Sequence[PagadorEntrada],
    partes_in: Sequence[ParteEntrada] = (),
    consumos_in: Sequence[ConsumoEntrada] = (),
    extras_in: Sequence[ExtraEntrada] = (),
    turno: int = 0,
    permitidas_inactivas: Optional[set[UUID]] = None,
    sin_marcar_in: Sequence[UUID] = (),
) -> RepartoArmado:
    """Valida los datos del gasto y calcula cuánto le toca a cada persona usando repartir()."""
    permitidas = permitidas_inactivas or set()
    por_id = {p.id: p for p in personas_ordenadas}
    orden_id = {p.id: i for i, p in enumerate(personas_ordenadas)}
    total_q = Decimal(total).quantize(CENTAVO)

    pagadores = _armar_pagadores(pagadores_in, total_q, por_id, orden_id, permitidas)
    partes_base = _armar_partes(partes_in, personas_ordenadas, por_id, permitidas)
    peso_en_gasto = {pid: peso for pid, peso, _, _ in partes_base}

    sin_marcar_set: set[UUID] = set()
    for pid in sin_marcar_in:
        if pid in sin_marcar_set:
            raise ErrorDivision(errores.PERSONA_DOS_VECES)
        _validar_persona(por_id, pid, permitidas)
        sin_marcar_set.add(pid)
    sin_marcar_orden = [p.id for p in personas_ordenadas if p.id in sin_marcar_set]

    consumos_armados: list[ConsumoArmado] = []
    consumos_motor: list[Consumo] = []
    for c in consumos_in:
        quienes: dict[UUID, Decimal] = {}
        for cp in c.consumen:
            if cp.participante_id in quienes:
                raise ErrorDivision(errores.PERSONA_DOS_VECES)
            persona = _validar_persona(por_id, cp.participante_id, permitidas)
            if cp.peso is not None:
                peso_c = Decimal(cp.peso)
            elif c.unidades is not None:
                peso_c = Decimal("1")
            else:
                peso_c = peso_en_gasto.get(cp.participante_id, Decimal(persona.peso))
            quienes[cp.participante_id] = peso_c.quantize(CENTAVO)
        quienes_orden = {pid: quienes[pid] for pid in sorted(quienes, key=lambda x: orden_id[x])}
        monto_c = Decimal(c.monto).quantize(CENTAVO)
        consumos_armados.append(
            ConsumoArmado(_limpiar_opcional(c.descripcion), monto_c, quienes_orden, c.unidades)
        )
        consumos_motor.append(Consumo(monto_c, quienes_orden, c.unidades))

    extras_armados: list[ExtraArmado] = []
    extras_motor: list[Extra] = []
    for e in extras_in:
        forma = e.forma or FORMA_HABITUAL[e.tipo]
        monto_e = Decimal(e.monto).quantize(CENTAVO)
        extras_armados.append(ExtraArmado(e.tipo, _limpiar_opcional(e.descripcion), monto_e, forma))
        extras_motor.append(Extra(monto_e, forma))

    personas_motor = [
        Persona(clave=pid, peso=peso, no_paga=no_paga)
        for pid, peso, _, no_paga in partes_base
    ]
    valores_motor = {pid: valor for pid, _, valor, _ in partes_base}
    reparto = repartir(
        total=total_q,
        personas=personas_motor,
        modo=modo,
        valores=valores_motor,
        consumos=consumos_motor,
        extras=extras_motor,
        turno=turno,
        sin_marcar=sin_marcar_orden,
    )
    partes_calc = [
        ParteCalculada(pid, peso, valor, no_paga, reparto.partes[pid], pid in sin_marcar_set)
        for pid, peso, valor, no_paga in partes_base
    ]
    return RepartoArmado(
        pagadores=pagadores,
        partes=partes_calc,
        consumos=consumos_armados,
        extras=extras_armados,
        diferencia=reparto.diferencia,
    )
