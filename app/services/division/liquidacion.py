"""
Saldos y pases pendientes de uno o más grupos de división (7.14 D1).

Usa tres consultas con SUM y GROUP BY (pagadores, partes, pases) sin importar cuántos grupos o
gastos haya, y pasa los totales por saldos() y pases_minimos() del motor (pases.py).
Cada moneda va aparte (ARS primero, USD después); nunca se mezclan.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from app.models.division import (
    GASTO_FIRME,
    PASE_RECHAZADO,
    GastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    PaseDivision,
)
from app.models.usuario import Moneda
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.pases import GastoHecho, Pase, pases_minimos, saldos

ORDEN_MONEDAS = (Moneda.ARS, Moneda.USD)


@dataclass(frozen=True)
class LiquidacionMoneda:
    moneda: Moneda
    gastado: Decimal
    saldos: dict[UUID, Decimal]
    pases: list[Pase]


def _a_decimal(valor: object) -> Decimal:
    if isinstance(valor, Decimal):
        return valor.quantize(CENTAVO)
    return Decimal(str(valor)).quantize(CENTAVO)


def _filtro_gastos_cuentan(grupo_ids: Sequence[UUID]) -> tuple:
    """Solo cuentan los gastos firmes y sin borrar."""
    return (
        GastoDivision.grupo_id.in_(grupo_ids),
        GastoDivision.estado == GASTO_FIRME,
        GastoDivision.borrado_en.is_(None),
    )


def liquidar_grupos(
    db: Session,
    grupo_ids: Sequence[UUID],
    personas_por_grupo: Optional[Mapping[UUID, Sequence[UUID]]] = None,
    con_pases: bool = True,
) -> dict[UUID, list[LiquidacionMoneda]]:
    """Calcula gastado, saldos y pases mínimos por grupo y moneda con 3 consultas agregadas."""
    if not grupo_ids:
        return {}

    cond_gastos = _filtro_gastos_cuentan(grupo_ids)
    # Un reintegro repartido baja pagos y partes; un ajuste compartido suma con signo a ambos.
    reintegro_de_quien_pago = case(
        (
            GastoDivision.reintegro_participante_id == PagadorGastoDivision.participante_id,
            GastoDivision.reintegro_monto,
        ),
        else_=0,
    )
    ajuste_de_quien_pago = case(
        (
            and_(
                GastoDivision.ajuste_compartido.is_(True),
                GastoDivision.ajuste_participante_id == PagadorGastoDivision.participante_id,
            ),
            GastoDivision.ajuste_monto,
        ),
        else_=0,
    )
    filas_pagos = db.execute(
        select(
            GastoDivision.grupo_id,
            GastoDivision.moneda,
            PagadorGastoDivision.participante_id,
            func.sum(
                PagadorGastoDivision.monto + ajuste_de_quien_pago - reintegro_de_quien_pago
            ),
        )
        .join(GastoDivision, PagadorGastoDivision.gasto_id == GastoDivision.id)
        .where(*cond_gastos)
        .group_by(
            GastoDivision.grupo_id, GastoDivision.moneda, PagadorGastoDivision.participante_id
        )
    ).all()

    filas_partes = db.execute(
        select(
            GastoDivision.grupo_id,
            GastoDivision.moneda,
            ParteGastoDivision.participante_id,
            func.sum(
                ParteGastoDivision.monto + ParteGastoDivision.ajuste - ParteGastoDivision.reintegro
            ),
        )
        .join(GastoDivision, ParteGastoDivision.gasto_id == GastoDivision.id)
        .where(*cond_gastos)
        .group_by(
            GastoDivision.grupo_id, GastoDivision.moneda, ParteGastoDivision.participante_id
        )
    ).all()

    filas_pases = db.execute(
        select(
            PaseDivision.grupo_id,
            PaseDivision.moneda,
            PaseDivision.de_id,
            PaseDivision.a_id,
            func.sum(PaseDivision.monto),
        )
        .where(
            PaseDivision.grupo_id.in_(grupo_ids),
            PaseDivision.borrado_en.is_(None),
            PaseDivision.estado != PASE_RECHAZADO,
        )
        .group_by(
            PaseDivision.grupo_id, PaseDivision.moneda, PaseDivision.de_id, PaseDivision.a_id
        )
    ).all()

    pagos: dict[tuple[UUID, Moneda], dict[UUID, Decimal]] = {}
    partes: dict[tuple[UUID, Moneda], dict[UUID, Decimal]] = {}
    pases: dict[tuple[UUID, Moneda], list[Pase]] = {}
    monedas_por_grupo: dict[UUID, set[Moneda]] = {gid: set() for gid in grupo_ids}

    for gid, mon, pid, total in filas_pagos:
        pagos.setdefault((gid, mon), {})[pid] = _a_decimal(total)
        monedas_por_grupo[gid].add(mon)
    for gid, mon, pid, total in filas_partes:
        partes.setdefault((gid, mon), {})[pid] = _a_decimal(total)
        monedas_por_grupo[gid].add(mon)
    for gid, mon, de_id, a_id, total in filas_pases:
        pases.setdefault((gid, mon), []).append(Pase(de=de_id, a=a_id, monto=_a_decimal(total)))
        monedas_por_grupo[gid].add(mon)

    salida: dict[UUID, list[LiquidacionMoneda]] = {}
    for gid in grupo_ids:
        ordenadas = [m for m in ORDEN_MONEDAS if m in monedas_por_grupo[gid]]
        base_personas = (
            list(personas_por_grupo[gid])
            if personas_por_grupo and gid in personas_por_grupo
            else []
        )
        lista_mon: list[LiquidacionMoneda] = []
        for mon in ordenadas:
            pag_m = pagos.get((gid, mon), {})
            par_m = partes.get((gid, mon), {})
            pas_m = pases.get((gid, mon), [])
            claves = list(
                dict.fromkeys(
                    [*base_personas, *pag_m, *par_m, *(p.de for p in pas_m), *(p.a for p in pas_m)]
                )
            )
            gastos_hechos = [GastoHecho(pag_m, par_m)] if (pag_m or par_m) else []
            saldos_m = saldos(claves, gastos_hechos, pas_m)
            gastado = sum(pag_m.values(), CERO).quantize(CENTAVO)
            pendientes = pases_minimos(saldos_m) if con_pases else []
            lista_mon.append(LiquidacionMoneda(mon, gastado, saldos_m, pendientes))
        salida[gid] = lista_mon
    return salida


def saldos_de_grupos(
    db: Session,
    grupo_ids: Sequence[UUID],
    personas_por_grupo: Optional[Mapping[UUID, Sequence[UUID]]] = None,
) -> dict[UUID, dict[Moneda, dict[UUID, Decimal]]]:
    """Por grupo y moneda (ARS primero, USD después), el saldo de cada participante."""
    liq = liquidar_grupos(db, grupo_ids, personas_por_grupo=personas_por_grupo, con_pases=False)
    return {
        gid: {m.moneda: m.saldos for m in monedas}
        for gid, monedas in liq.items()
    }
