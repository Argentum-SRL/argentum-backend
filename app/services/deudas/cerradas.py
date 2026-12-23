"""
Deudas cerradas (7.1 T7a): las que ya no están en el resumen porque se saldaron, se perdonaron
o terminaron (un préstamo o adelanto con todo pago). La pantalla Deudas las muestra aparte para
poder ver qué pasó y deshacer algo anotado por error (borrar un pago o un perdón las reabre).

Solo lee. El descubierto no entra: sigue al saldo de su billetera (T3).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.deuda import Deuda, EstadoDeuda, TipoDeuda, TipoMovimientoDeuda
from app.services.deudas.resumen import resumir_deuda, terminada
from app.utils.fecha import hoy_argentina

LIMITE_CERRADAS = 50


@dataclass(frozen=True)
class DeudaCerrada:
    """Una deuda que ya terminó: cuánto fue en total y cuándo se cerró."""

    id: UUID
    sentido: str
    tipo: str
    nombre: str
    moneda: str
    estado: str
    monto: Decimal
    fecha_cierre: Optional[date]


def _cerrada(deuda: Deuda, hoy: date) -> DeudaCerrada:
    """Total de lo anotado (altas) y fecha de cierre, o la del último pago si no tiene."""
    pasados = [m for m in deuda.movimientos if m.fecha <= hoy]
    total = sum(
        (Decimal(str(m.monto_capital)) for m in pasados if m.tipo == TipoMovimientoDeuda.ALTA),
        Decimal("0.00"),
    )
    cierre = deuda.fecha_cierre or max((m.fecha for m in pasados), default=deuda.fecha_inicio)
    estado = EstadoDeuda.SALDADA if deuda.estado == EstadoDeuda.ACTIVA else deuda.estado
    return DeudaCerrada(
        id=deuda.id, sentido=deuda.sentido.value, tipo=deuda.tipo.value, nombre=deuda.nombre,
        moneda=deuda.moneda.value, estado=estado.value, monto=total, fecha_cierre=cierre,
    )


def deudas_cerradas(
    db: Session, usuario_id: UUID, hoy: Optional[date] = None, limite: int = LIMITE_CERRADAS
) -> list[DeudaCerrada]:
    """Las últimas deudas cerradas de la persona, la más nueva primero."""
    ref_hoy = hoy or hoy_argentina()
    deudas = db.execute(
        select(Deuda)
        .where(
            Deuda.usuario_id == usuario_id,
            Deuda.tipo != TipoDeuda.DESCUBIERTO,
            Deuda.grupo_division_id.is_(None),
        )
        .options(selectinload(Deuda.movimientos), selectinload(Deuda.billetera))
    ).scalars().all()
    cerradas = [
        _cerrada(d, ref_hoy)
        for d in deudas
        if d.estado != EstadoDeuda.ACTIVA or terminada(resumir_deuda(d, ref_hoy))
    ]
    cerradas.sort(key=lambda c: (c.fecha_cierre or date.min, c.nombre), reverse=True)
    return cerradas[:limite]
