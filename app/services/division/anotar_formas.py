"""
Validación y comparación de formas de pago de un gasto de división (7.14 D2).

Funciones movidas sin cambios desde anotar_gastos.py para respetar el tope de 400 líneas.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.division import GastoDivision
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
})


def _mismo_pago(nuevo: Optional[dict[str, Any]], previo: dict[str, Any]) -> bool:
    """True si se eligió la misma forma de pago que ya tenía."""
    sin_internas = [
        {k: v for k, v in (d or {}).items() if k not in _CLAVES_INTERNAS_PAGO}
        for d in (nuevo, previo)
    ]
    return sin_internas[0] == sin_internas[1]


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
