"""
Cuotas que salen solas (7.1 T1): préstamo de banco o billetera y adelanto de sueldo.

Como las cuotas sin tarjeta (VG), al dar de alta la deuda se anota un pago por cada cuota del
plan, con su fecha de vencimiento y la nota "Débito automático". Si hay cuenta, cada pago tiene
dos transacciones: la devolución (no es gasto) y el costo (interés + IVA, gasto en Banco >
Intereses). Las de fecha futura mueven el saldo con el job de las 00:05; el resumen solo cuenta
los pagos con fecha de hoy o anterior. Así, si la persona no anota nada, la cuota igual queda
registrada (P1). Si no la pagó, la marca como no pagada y la cuota pasa a estar atrasada.

Cuando cambia el plan (cuota real, fecha de cobro, cuenta), los débitos automáticos futuros se
vuelven a armar y los que ya salieron se corrigen al monto del plan nuevo (moviendo la
diferencia de saldo). Los pagos que anotó la persona a mano no se tocan: solo se vuelven a
separar entre devolución y costo.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.deuda import (
    ROL_COSTO,
    ROL_DEVUELTO,
    Deuda,
    MovimientoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.services.deudas.calculo import CuotaPlan, plan_de_deuda, separar_pago
from app.services.deudas.vinculos import (
    CERO,
    agregar_transaccion,
    borrar_movimiento,
    cambiar_monto,
    quitar_transaccion,
    transacciones_de,
)

NOTA_AUTOMATICA = "Débito automático"


def es_automatico(mov: MovimientoDeuda) -> bool:
    """True si el pago lo anotó la app como débito automático de una cuota."""
    return (
        mov.tipo == TipoMovimientoDeuda.PAGO
        and mov.numero_cuota is not None
        and mov.nota == NOTA_AUTOMATICA
    )


def descripcion_cuota(deuda: Deuda, numero: int, total: int, costo: bool) -> str:
    """Texto de la transacción de una cuota."""
    if deuda.tipo == TipoDeuda.ADELANTO_SUELDO:
        base = f"adelanto de sueldo de {deuda.nombre}"
        return f"Interés e IVA del {base}" if costo else f"Devolución del {base}"
    base = f"cuota {numero} de {total} del préstamo de {deuda.nombre}"
    return f"Interés e IVA de la {base}" if costo else f"Cuota {numero} de {total} del préstamo de {deuda.nombre}"


def _numeros_con_pago(deuda: Deuda) -> set[int]:
    return {
        m.numero_cuota
        for m in deuda.movimientos
        if m.tipo == TipoMovimientoDeuda.PAGO and m.numero_cuota is not None
    }


def anotar_pago_de_cuota(
    db: Session,
    deuda: Deuda,
    cuota: CuotaPlan,
    total_cuotas: int,
    capital: Decimal,
    costo: Decimal,
    fecha: date,
    billetera: Optional[Billetera],
    hoy: date,
    nota: Optional[str],
) -> MovimientoDeuda:
    """Anota el pago de una cuota (movimiento y, si hay cuenta, sus dos transacciones)."""
    mov = MovimientoDeuda(
        deuda_id=deuda.id,
        usuario_id=deuda.usuario_id,
        tipo=TipoMovimientoDeuda.PAGO,
        monto_capital=capital,
        monto_costo=costo,
        numero_cuota=cuota.numero,
        fecha=fecha,
        nota=nota,
    )
    deuda.movimientos.append(mov)
    db.add(mov)
    db.flush()
    if billetera is not None:
        agregar_transaccion(
            db, deuda, mov, billetera, ROL_DEVUELTO, capital, fecha,
            descripcion_cuota(deuda, cuota.numero, total_cuotas, costo=False), hoy,
        )
        agregar_transaccion(
            db, deuda, mov, billetera, ROL_COSTO, costo, fecha,
            descripcion_cuota(deuda, cuota.numero, total_cuotas, costo=True), hoy,
        )
    return mov


def programar_cuotas(
    db: Session,
    deuda: Deuda,
    billetera: Optional[Billetera],
    hoy: date,
    solo_futuras: bool = False,
) -> int:
    """
    Anota como débito automático cada cuota del plan que no tiene pago. Con solo_futuras, solo
    las que vencen después de hoy (las vencidas quedan atrasadas). Devuelve cuántas anotó.
    """
    plan = plan_de_deuda(deuda)
    con_pago = _numeros_con_pago(deuda)
    anotadas = 0
    for cuota in plan:
        if cuota.numero in con_pago or cuota.fecha_vencimiento is None:
            continue
        if solo_futuras and cuota.fecha_vencimiento <= hoy:
            continue
        anotar_pago_de_cuota(
            db, deuda, cuota, len(plan), cuota.capital, cuota.costo,
            cuota.fecha_vencimiento, billetera, hoy, NOTA_AUTOMATICA,
        )
        anotadas += 1
    return anotadas


def _ajustar_transacciones(
    db: Session,
    deuda: Deuda,
    mov: MovimientoDeuda,
    capital: Decimal,
    costo: Decimal,
    total_cuotas: int,
    hoy: date,
) -> None:
    """Deja las transacciones de un pago con la devolución y el costo nuevos."""
    txs = transacciones_de(db, mov)
    por_rol = {tx.rol_deuda: tx for tx in txs}
    billetera = None
    if txs:
        billetera = db.get(Billetera, txs[0].billetera_id)
    for rol, monto, es_costo in ((ROL_DEVUELTO, capital, False), (ROL_COSTO, costo, True)):
        tx = por_rol.get(rol)
        if tx is not None and monto <= CERO:
            quitar_transaccion(db, tx)
        elif tx is not None:
            cambiar_monto(db, tx, monto)
        elif billetera is not None and monto > CERO:
            agregar_transaccion(
                db, deuda, mov, billetera, rol, monto, mov.fecha,
                descripcion_cuota(deuda, mov.numero_cuota or 1, total_cuotas, costo=es_costo), hoy,
            )


def reprogramar(db: Session, deuda: Deuda, billetera: Optional[Billetera], hoy: date) -> None:
    """
    Vuelve a armar las cuotas con el plan actual de la deuda:
    - débitos automáticos futuros: se borran y se anotan de nuevo (en la cuenta que se pase);
    - débitos automáticos que ya salieron: quedan con el monto del plan nuevo;
    - pagos anotados a mano: mismo monto, separado de nuevo entre devolución y costo.
    """
    for mov in [m for m in deuda.movimientos if es_automatico(m) and m.fecha > hoy]:
        borrar_movimiento(db, mov)
    plan = {c.numero: c for c in plan_de_deuda(deuda)}
    for mov in [m for m in deuda.movimientos if m.tipo == TipoMovimientoDeuda.PAGO]:
        cuota = plan.get(mov.numero_cuota) if mov.numero_cuota is not None else None
        if cuota is None:
            continue
        if es_automatico(mov):
            capital, costo = cuota.capital, cuota.costo
        else:
            capital, costo = separar_pago(mov.monto_capital + mov.monto_costo, cuota)
        if capital <= CERO and costo <= CERO:
            continue
        mov.monto_capital, mov.monto_costo = capital, costo
        _ajustar_transacciones(db, deuda, mov, capital, costo, len(plan), hoy)
    db.flush()
    programar_cuotas(db, deuda, billetera, hoy, solo_futuras=True)
    db.flush()
