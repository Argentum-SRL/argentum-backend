"""
Reglas para tarjetas de crédito archivadas que todavía tienen deuda pendiente.

Una tarjeta archivada con deuda sigue contando en vencimientos, avisos y pagos;
solo deja de ofrecerse para compras nuevas.
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import EstadoTarjeta, TarjetaCredito
from app.utils.cuotas import monto_efectivo_cuota_sql


def cond_tarjeta_que_cuenta():
    """
    Condición SQL sobre TarjetaCredito: activa, o archivada con alguna cuota impaga
    distinta de cero o algún saldo arrastrado activo con monto restante mayor a cero.
    """
    tiene_cuota = (
        select(Cuota.id)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .where(
            GrupoCuotas.tarjeta_id == TarjetaCredito.id,
            Cuota.pagada == False,
            monto_efectivo_cuota_sql() != Decimal("0"),
        )
        .exists()
    )
    tiene_saldo = (
        select(SaldoArrastradoTarjeta.id)
        .where(
            SaldoArrastradoTarjeta.tarjeta_id == TarjetaCredito.id,
            SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
            SaldoArrastradoTarjeta.monto_restante > Decimal("0"),
        )
        .exists()
    )
    return or_(
        TarjetaCredito.estado == EstadoTarjeta.ACTIVA,
        and_(
            TarjetaCredito.estado == EstadoTarjeta.ARCHIVADA,
            or_(tiene_cuota, tiene_saldo),
        ),
    )


def deuda_pendiente(db: Session, tarjeta: TarjetaCredito) -> dict[str, Decimal]:
    """
    Devuelve la deuda pendiente de la tarjeta separada por moneda ({"ARS": ..., "USD": ...}):
    cuotas impagas por moneda del grupo más saldos arrastrados activos. Nunca negativo.
    """
    # Import local: resumen_tarjeta_service depende de tarjeta_service, que usa este módulo
    from app.services.resumen_tarjeta_service import _tabla_saldo_arrastrado_existe

    totales: dict[str, Decimal] = {"ARS": Decimal("0"), "USD": Decimal("0")}
    moneda_tarjeta = (
        tarjeta.moneda.value if hasattr(tarjeta.moneda, "value") else str(tarjeta.moneda)
    )

    filas_cuotas = (
        db.query(
            GrupoCuotas.moneda,
            func.coalesce(func.sum(monto_efectivo_cuota_sql()), Decimal("0")),
        )
        .join(Cuota, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta.id,
            Cuota.pagada == False,
        )
        .group_by(GrupoCuotas.moneda)
        .all()
    )
    for moneda, total in filas_cuotas:
        mon_str = (
            (moneda.value if hasattr(moneda, "value") else str(moneda))
            if moneda is not None
            else moneda_tarjeta
        )
        if mon_str in totales:
            totales[mon_str] += Decimal(str(total or 0))

    if _tabla_saldo_arrastrado_existe(db):
        filas_saldos = (
            db.query(
                SaldoArrastradoTarjeta.moneda,
                func.coalesce(func.sum(SaldoArrastradoTarjeta.monto_restante), Decimal("0")),
            )
            .filter(
                SaldoArrastradoTarjeta.tarjeta_id == tarjeta.id,
                SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
            )
            .group_by(SaldoArrastradoTarjeta.moneda)
            .all()
        )
        for moneda, total in filas_saldos:
            mon_str = moneda.value if hasattr(moneda, "value") else str(moneda)
            if mon_str in totales:
                totales[mon_str] += Decimal(str(total or 0))

    return {
        "ARS": max(Decimal("0"), totales["ARS"]),
        "USD": max(Decimal("0"), totales["USD"]),
    }
