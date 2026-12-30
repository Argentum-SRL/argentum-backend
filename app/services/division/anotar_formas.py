"""
Validación y comparación de formas de pago de un gasto de división (7.14 D2).

También decide, cuando cambian los medios de un gasto, a cuál sigue cada anotación.
"""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.division import AnotacionDivision, GastoDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    TipoTransaccion,
    Transaccion,
)
from app.services.definiciones_service import (
    Naturaleza,
    es_billetera_de_inversion,
    es_espejo,
    naturaleza,
)
from app.services.division import anotar_cuentas as ac, errores
from app.services.division.anotar_reintegro import disponible_de
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision

# Clases de movimiento con las que se puede haber pagado un gasto del grupo.
_SIRVEN_DE_PAGO = (
    Naturaleza.EGRESO,
    Naturaleza.PADRE_CUOTAS,
    Naturaleza.COBRO_SUSCRIPCION,
    Naturaleza.CARGO_DE_PAGO,
)


def _misma_plata(compra: Optional[Transaccion], monto_a: Decimal, gasto: GastoDivision) -> bool:
    return (
        compra is not None
        and Decimal(str(compra.monto)).quantize(CENTAVO) == monto_a
        and ac.valor_enum(compra.moneda) == ac.valor_enum(gasto.moneda)
        and compra.fecha == gasto.fecha
    )


_CLAVES_INTERNAS_PAGO = frozenset({
    "fechas_prepago",
    "recibe_reintegro",
    "reintegro_de_mas",
    "descuento_de_mas",
    "resto_sin_anotar",
    "categorias",
    "prepago_id",
    "cuotas_pagadas",
    "congelada_hasta",
    "cuenta_del_par",
    "cuenta_reintegro_de_mas",
    "cuenta_descuento_de_mas",
})
_CLAVES_DE_DONDE_SALIO = ("transaccion_id", "tarjeta_id", "cuenta_id")


def _mismo_pago(nuevo: Optional[dict[str, Any]], previo: dict[str, Any]) -> bool:
    """True si se eligió la misma forma de pago que ya tenía."""
    sin_internas = [
        {k: v for k, v in (d or {}).items() if k not in _CLAVES_INTERNAS_PAGO}
        for d in (nuevo, previo)
    ]
    return sin_internas[0] == sin_internas[1]


def _mismo_lugar(nuevo: dict[str, Any], previo: dict[str, Any]) -> bool:
    """True si sale del mismo movimiento, tarjeta o cuenta, aunque cambie el monto o las cuotas."""
    lugares = [tuple(d.get(k) for k in _CLAVES_DE_DONDE_SALIO) for d in (nuevo, previo)]
    return any(lugares[0]) and lugares[0] == lugares[1]


def seguir_a_las_compras(
    db: Session, anots: Sequence[AnotacionDivision], lista: Sequence[dict[str, Any]]
) -> list[AnotacionDivision]:
    """
    Con los medios nuevos, pone cada anotación en la posición del suyo, para que la compra, su
    categoría y su reintegro no queden en otro medio al cambiar el orden. Primero el mismo pago y
    después el mismo lugar; las demás quedan donde estaban o en la primera posición libre.
    """
    destino: dict[int, AnotacionDivision] = {}
    sueltas = list(anots)
    for coincide in (_mismo_pago, _mismo_lugar):
        for i, nuevo in enumerate(lista):
            iguales = [
                a for a in sueltas
                if i not in destino and a.datos_pago and coincide(nuevo, a.datos_pago)
            ]
            if iguales:
                destino[i] = next((a for a in iguales if a.medio == i), iguales[0])
                sueltas.remove(destino[i])
    for a in sorted(sueltas, key=lambda x: x.medio in destino):
        libre = next(i for i in range(len(anots) + len(lista) + 1) if i not in destino)
        destino[a.medio if a.medio not in destino else libre] = a
    if any(a.medio != i for i, a in destino.items()):
        for a in anots:  # El medio es único por gasto y persona: primero se corren todas.
            a.medio += 1000
        db.flush()
        for i, a in destino.items():
            a.medio = i
        db.flush()
    return [destino[i] for i in sorted(destino)]


def _misma_forma(
    db: Session, compra: Transaccion, forma: tuple[UUID, Optional[UUID], MetodoPago, int]
) -> bool:
    billetera_id, tarjeta_id, metodo, cuotas = forma
    if (
        compra.billetera_id != billetera_id
        or compra.tarjeta_id != tarjeta_id
        or compra.metodo_pago != metodo
    ):
        return False
    gc = db.get(GrupoCuotas, compra.grupo_cuotas_id) if compra.grupo_cuotas_id else None
    return (gc.cantidad_cuotas if gc is not None else 1) == cuotas


def _validar_enganchada(
    db: Session, usuario_id: UUID, tx_id: UUID, gasto: GastoDivision, monto_a: Decimal
) -> Transaccion:
    tx = db.execute(
        select(Transaccion).where(Transaccion.id == tx_id, Transaccion.usuario_id == usuario_id)
    ).scalar_one_or_none()
    if tx is None:
        raise ErrorDivision(errores.PAGO_NO_EXISTE, 404)
    b = db.get(Billetera, tx.billetera_id)
    confirmada = tx.estado_verificacion in (None, EstadoVerificacionTransaccion.CONFIRMADA)
    if (
        tx.tipo != TipoTransaccion.EGRESO
        or not confirmada
        or tx.rol_deuda is not None
        or tx.movimiento_deuda_id is not None
        or tx.anotacion_division_id is not None
        or es_espejo(tx)
        or naturaleza(tx) not in _SIRVEN_DE_PAGO
        or b is None
        or es_billetera_de_inversion(b)
    ):
        raise ErrorDivision(errores.PAGO_NO_SIRVE, 400)
    if ac.valor_enum(tx.moneda) != ac.valor_enum(gasto.moneda):
        raise ErrorDivision(errores.PAGO_OTRA_MONEDA, 400)
    if disponible_de(db, tx) < monto_a:
        raise ErrorDivision(errores.PAGO_CHICO, 400)
    return tx
