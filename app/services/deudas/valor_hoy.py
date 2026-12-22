"""
Cuánto vale hoy una deuda en pesos sin interés (7.1 T8a; base para 7.4 Inflación). Solo lee.

En una deuda con una persona no hay interés, así que la inflación cambia quién gana: el que
debe devuelve pesos que valen menos. Cada alta y cada devolución se lleva a pesos de hoy con el
IPC (utils/finanzas.deflactar_monto, la misma cuenta que "En pesos de hoy" de Análisis) y se
restan. Es solo información: nunca cambia lo anotado ni lo que hay que devolver. En dólares no
se muestra (P8), tampoco si pasó poco tiempo o la diferencia es chica.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.deuda import Deuda, TipoDeuda, TipoMovimientoDeuda
from app.models.usuario import Moneda
from app.services.gasto_filas import indices_ipc
from app.utils.finanzas import deflactar_monto

CERO = Decimal("0.00")
DIAS_MINIMOS = 60
DIFERENCIA_MINIMA = Decimal("1.05")


def valor_de_hoy(db: Session, deuda: Deuda, saldo: Decimal, hoy: date) -> Optional[Decimal]:
    """Lo que falta en pesos de hoy; None si no corresponde mostrarlo o falta el dato del IPC."""
    if deuda.tipo != TipoDeuda.PERSONA or deuda.moneda != Moneda.ARS or saldo <= CERO:
        return None
    movimientos = [m for m in deuda.movimientos if m.fecha <= hoy]
    if not movimientos or min(m.fecha for m in movimientos) > hoy - timedelta(days=DIAS_MINIMOS):
        return None
    indices = indices_ipc(db)
    if not indices:
        return None
    if min(m.fecha for m in movimientos) < _primer_mes(indices):
        return None
    total = CERO
    for mov in movimientos:
        # Un mes sin IPC publicado (el actual o el pasado) queda en su valor.
        ajuste = deflactar_monto(mov.monto_capital, mov.fecha, hoy, indices)
        total += ajuste.monto if mov.tipo == TipoMovimientoDeuda.ALTA else -ajuste.monto
    total = total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return total if total >= saldo * DIFERENCIA_MINIMA else None


def _primer_mes(indices: dict[str, Decimal]) -> date:
    """Primer mes con índice de precios."""
    primero = min(indices)
    return date(int(primero[:4]), int(primero[5:7]), 1)
