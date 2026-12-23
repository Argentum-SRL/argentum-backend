"""
Descuentos y recargos de un gasto de división (7.14 D2, E5).

El total, los pagadores y las partes guardadas siguen siendo los del ticket. El ajuste (x < 0
descuento, x > 0 recargo) es siempre de uno de quienes pagaron: lo que puso de verdad es A + x.
Si se comparte, x se reparte con el motor según lo que le tocó a cada uno y se guarda en
partes_gasto_division.ajuste; si no se comparte, los saldos del grupo no cambian.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from app.core.division import ModoReparto
from app.models.division import GastoDivision, ParteGastoDivision
from app.services.division import errores
from app.services.division.calculo import CENTAVO, CERO, Persona, repartir
from app.services.division.errores import ErrorDivision

SIN_CAMBIO_AJUSTE = object()


@dataclass(frozen=True)
class AjusteEntrada:
    """Descuento o recargo recibido desde la API."""

    tipo: str
    monto: Decimal
    compartir: bool = False
    participante_id: Optional[UUID] = None


@dataclass(frozen=True)
class AjusteResuelto:
    """Ajuste ya validado, con signo y con su reparto entre las partes si es compartido."""

    monto_con_signo: Decimal
    participante_id: UUID
    compartido: bool
    partes: dict[UUID, Decimal]


def _entrada_desde_gasto(gasto: GastoDivision) -> Optional[AjusteEntrada]:
    if gasto.ajuste_monto is None:
        return None
    x = Decimal(gasto.ajuste_monto).quantize(CENTAVO)
    return AjusteEntrada(
        tipo="descuento" if x < CERO else "recargo",
        monto=abs(x).quantize(CENTAVO),
        compartir=bool(gasto.ajuste_compartido),
        participante_id=gasto.ajuste_participante_id,
    )


def resolver_ajuste(
    entrada: Any,
    quien_id: UUID,
    pagadores: Mapping[UUID, Decimal],
    partes: Mapping[UUID, Decimal],
    personas_ids: set[UUID],
    turno: int,
    gasto_actual: Optional[GastoDivision] = None,
) -> Optional[AjusteResuelto]:
    """Resuelve participante, valida tope y calcula partes.ajuste si es compartido."""
    if entrada is SIN_CAMBIO_AJUSTE:
        entrada = _entrada_desde_gasto(gasto_actual) if gasto_actual is not None else None
    if entrada is None:
        return None

    if entrada.participante_id is not None:
        if entrada.participante_id not in personas_ids:
            raise ErrorDivision(errores.NO_EXISTE_PERSONA, 404)
        pid = entrada.participante_id
    elif len(pagadores) == 1:
        pid = next(iter(pagadores))
    elif quien_id in pagadores:
        pid = quien_id
    else:
        raise ErrorDivision(errores.AJUSTE_DE_OTRO)

    if pid not in pagadores:
        raise ErrorDivision(errores.AJUSTE_DE_OTRO)

    monto_abs = Decimal(entrada.monto).quantize(CENTAVO)
    if entrada.tipo == "descuento" and monto_abs >= Decimal(pagadores[pid]):
        raise ErrorDivision(errores.DESCUENTO_GRANDE)
    x = (-monto_abs if entrada.tipo == "descuento" else monto_abs).quantize(CENTAVO)

    partes_aj: dict[UUID, Decimal] = {}
    if entrada.compartir:
        abs_map = repartir(
            monto_abs,
            [Persona(p_id) for p_id in partes],
            ModoReparto.PARTES,
            valores=partes,
            turno=turno,
        ).partes
        signo = Decimal("-1") if x < CERO else Decimal("1")
        partes_aj = {p_id: (val * signo).quantize(CENTAVO) for p_id, val in abs_map.items()}
    return AjusteResuelto(x, pid, bool(entrada.compartir), partes_aj)


def pagadores_y_partes_con_ajuste(
    pagadores: Mapping[UUID, Decimal],
    partes: Mapping[UUID, Decimal],
    ajuste: Optional[AjusteResuelto],
) -> tuple[dict[UUID, Decimal], dict[UUID, Decimal]]:
    """Lo que puso cada pagador (A + x) y la base de cada parte (monto + ajuste) para reintegros."""
    pags = {pid: Decimal(m).quantize(CENTAVO) for pid, m in pagadores.items()}
    pars = {pid: Decimal(m).quantize(CENTAVO) for pid, m in partes.items()}
    if ajuste is not None:
        pags[ajuste.participante_id] = (
            pags[ajuste.participante_id] + ajuste.monto_con_signo
        ).quantize(CENTAVO)
        for pid, aj in ajuste.partes.items():
            pars[pid] = (pars[pid] + aj).quantize(CENTAVO)
    return pags, pars


def aplicar_ajuste_a_gasto(gasto: GastoDivision, ajuste: Optional[AjusteResuelto]) -> None:
    """Copia el ajuste resuelto (o None) a las tres columnas del gasto."""
    gasto.ajuste_monto = ajuste.monto_con_signo if ajuste else None
    gasto.ajuste_participante_id = ajuste.participante_id if ajuste else None
    gasto.ajuste_compartido = ajuste.compartido if ajuste else None


def foto_ajuste_de(gasto: GastoDivision, personas: Sequence[Any]) -> Optional[dict[str, Any]]:
    return foto_ajuste(
        gasto.ajuste_monto, gasto.ajuste_participante_id, gasto.ajuste_compartido,
        {p.id: p.nombre for p in personas},
    )


def foto_ajuste_resuelto(
    ajuste: Optional[AjusteResuelto], nombres: Mapping[UUID, str]
) -> Optional[dict[str, Any]]:
    if ajuste is None:
        return None
    return foto_ajuste(ajuste.monto_con_signo, ajuste.participante_id, ajuste.compartido, nombres)


def foto_ajuste(
    ajuste_monto: Optional[Decimal],
    ajuste_participante_id: Optional[UUID],
    ajuste_compartido: Optional[bool],
    nombres: Mapping[UUID, str],
) -> Optional[dict[str, Any]]:
    """Foto JSON del ajuste para los eventos del historial (None si el gasto no tiene ajuste)."""
    if ajuste_monto is None or ajuste_participante_id is None:
        return None
    x = Decimal(ajuste_monto).quantize(CENTAVO)
    return {
        "tipo": "descuento" if x < CERO else "recargo",
        "monto": str(abs(x).quantize(CENTAVO)),
        "compartido": bool(ajuste_compartido),
        "participante_id": str(ajuste_participante_id),
        "nombre": nombres[ajuste_participante_id],
    }


def ajuste_dict(
    gasto: GastoDivision,
    partes: Sequence[ParteGastoDivision],
    nombres: Mapping[UUID, str],
) -> Optional[dict[str, Any]]:
    """Resumen del ajuste para GastoDetalleRead, con las partes con signo si es compartido."""
    if gasto.ajuste_monto is None or gasto.ajuste_participante_id is None:
        return None
    x = Decimal(gasto.ajuste_monto).quantize(CENTAVO)
    pid = gasto.ajuste_participante_id
    return {
        "tipo": "descuento" if x < CERO else "recargo",
        "monto": abs(x).quantize(CENTAVO),
        "compartido": bool(gasto.ajuste_compartido),
        "participante_id": pid,
        "nombre": nombres[pid],
        "partes": [
            {
                "participante_id": pt.participante_id,
                "monto": Decimal(pt.ajuste).quantize(CENTAVO),
            }
            for pt in partes
        ]
        if gasto.ajuste_compartido
        else [],
    }
