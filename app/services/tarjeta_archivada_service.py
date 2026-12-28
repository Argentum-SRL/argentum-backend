"""
Reglas para tarjetas de crédito archivadas que todavía tienen deuda pendiente.

Una tarjeta archivada con deuda sigue contando en vencimientos, avisos y pagos;
solo deja de ofrecerse para compras nuevas.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.suscripcion import EstadoSuscripcion, Suscripcion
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
    Devuelve la deuda pendiente de la tarjeta separada por moneda ({"ARS": ..., "USD": ...}),
    sumando por resumen en orden de vencimiento: una devolución baja su resumen y los siguientes,
    nunca uno anterior. Nunca negativo.
    """
    # Import local: resumen_tarjeta_service depende de tarjeta_service, que usa este módulo
    from app.services.resumen_tarjeta_service import (
        _tabla_saldo_arrastrado_existe,
        es_del_mismo_resumen,
    )

    items_por_moneda: dict[str, list[tuple[date, Decimal]]] = {"ARS": [], "USD": []}
    moneda_tarjeta = (
        tarjeta.moneda.value if hasattr(tarjeta.moneda, "value") else str(tarjeta.moneda)
    )

    filas_cuotas = (
        db.query(
            GrupoCuotas.moneda,
            Cuota.fecha_vencimiento,
            monto_efectivo_cuota_sql(),
        )
        .join(Cuota, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta.id,
            Cuota.pagada == False,
        )
        .all()
    )
    for moneda, venc, monto in filas_cuotas:
        mon_str = (
            (moneda.value if hasattr(moneda, "value") else str(moneda))
            if moneda is not None
            else moneda_tarjeta
        )
        if mon_str in items_por_moneda:
            items_por_moneda[mon_str].append((venc, Decimal(str(monto or 0))))

    if _tabla_saldo_arrastrado_existe(db):
        filas_saldos = (
            db.query(
                SaldoArrastradoTarjeta.moneda,
                SaldoArrastradoTarjeta.fecha_vencimiento_resumen,
                SaldoArrastradoTarjeta.monto_restante,
            )
            .filter(
                SaldoArrastradoTarjeta.tarjeta_id == tarjeta.id,
                SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
            )
            .all()
        )
        for moneda, venc, restante in filas_saldos:
            mon_str = moneda.value if hasattr(moneda, "value") else str(moneda)
            if mon_str in items_por_moneda:
                items_por_moneda[mon_str].append((venc, Decimal(str(restante or 0))))

    resultado: dict[str, Decimal] = {}
    for mon_str, items in items_por_moneda.items():
        items.sort(key=lambda it: it[0])
        resumenes: list[tuple[date, Decimal]] = []
        for venc, monto in items:
            encontrado = False
            for idx, (f_rep, total_r) in enumerate(resumenes):
                if es_del_mismo_resumen(tarjeta, venc, f_rep):
                    resumenes[idx] = (f_rep, total_r + monto)
                    encontrado = True
                    break
            if not encontrado:
                resumenes.append((venc, monto))

        deuda = Decimal("0")
        favor = Decimal("0")
        for _, neto in resumenes:
            if neto > Decimal("0"):
                cubierto = min(favor, neto)
                favor -= cubierto
                deuda += neto - cubierto
            elif neto < Decimal("0"):
                favor += -neto
        resultado[mon_str] = max(Decimal("0"), deuda)

    return resultado


def suscripciones_activas(db: Session, tarjeta: TarjetaCredito) -> list[str]:
    """Devuelve los nombres de las suscripciones activas de la tarjeta, ordenados por nombre."""
    filas = (
        db.query(Suscripcion.nombre)
        .filter(
            Suscripcion.tarjeta_id == tarjeta.id,
            Suscripcion.estado == EstadoSuscripcion.ACTIVA,
        )
        .order_by(Suscripcion.nombre.asc())
        .all()
    )
    return [fila[0] for fila in filas]
