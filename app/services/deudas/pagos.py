"""
Pagos de lo que la persona debe (7.1 T1, Debés).

- Persona: devoluciones parciales, sin interés. Si devolvió todo (o más, P1), la deuda queda
  saldada; nada se frena.
- Préstamo y adelanto: las cuotas salen solas (programa.py). Si una no se pagó, se marca como no
  pagada y pasa a estar atrasada (días de atraso y situación en la Central de Deudores salen del
  resumen). Una cuota atrasada, o la de un préstamo sin cuenta, se paga a mano: lo que se pague
  de más que el plan es costo (punitorios, cargos).
- Cancelar antes: se borran los débitos futuros y se paga lo que falta devolver hoy (o lo que
  diga la persona; si es más, la diferencia es costo).
- Borrar un movimiento devuelve el saldo que movió.
- El descubierto (T3) no se paga, cancela ni borra desde acá: sigue al saldo de la billetera.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.deuda import (
    ROL_COBRADO,
    ROL_COSTO,
    ROL_DEVUELTO,
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.services.deudas import errores
from app.services.deudas.calculo import plan_de_deuda, separar_pago
from app.services.deudas.descubierto import frenar_si_es_descubierto
from app.services.deudas.deudas_de_grupo import frenar_si_es_de_grupo
from app.services.deudas.programa import anotar_pago_de_cuota, es_automatico, programar_cuotas
from app.services.deudas.vinculos import (
    CERO,
    agregar_transaccion,
    borrar_movimiento,
    cuenta_de,
)
from app.utils.fecha import hoy_argentina

CENTAVO = Decimal("0.01")
NOTA_CANCELACION = "Cancelación anticipada"


def obtener_deuda(db: Session, usuario_id: UUID, deuda_id: UUID) -> Deuda:
    """La deuda de la persona; 404 si no existe o es de otra persona."""
    deuda = db.execute(
        select(Deuda).where(Deuda.id == deuda_id, Deuda.usuario_id == usuario_id)
    ).scalar_one_or_none()
    if deuda is None:
        raise errores.ErrorDeuda(errores.NO_EXISTE_DEUDA, 404)
    return deuda


def saldo_a(deuda: Deuda, fecha: date) -> Decimal:
    """Lo que falta devolver según lo anotado hasta esa fecha (puede ser negativo, P1)."""
    saldo = CERO
    for mov in deuda.movimientos:
        if mov.fecha > fecha:
            continue
        saldo += mov.monto_capital if mov.tipo == TipoMovimientoDeuda.ALTA else -mov.monto_capital
    return saldo


def _billetera(db: Session, deuda: Deuda, billetera_id: Optional[UUID]) -> Optional[Billetera]:
    """La cuenta elegida o, si no se eligió, la de la deuda (si tiene)."""
    if billetera_id is not None:
        return cuenta_de(db, deuda.usuario_id, billetera_id, deuda.moneda)
    if deuda.billetera_id is not None:
        return db.get(Billetera, deuda.billetera_id)
    return None


def _fecha_pago(fecha: Optional[date], hoy: date) -> date:
    fecha = fecha or hoy
    if fecha > hoy:
        raise errores.ErrorDeuda(errores.PAGO_FUTURO)
    return fecha


def _activa(deuda: Deuda) -> None:
    if deuda.estado != EstadoDeuda.ACTIVA:
        raise errores.ErrorDeuda(errores.YA_CERRADA)


def actualizar_estado(db: Session, deuda: Deuda, hoy: date) -> None:
    """
    Persona: saldada cuando no falta nada (o devolvió de más); vuelve a activa si otra vez
    falta algo y no hay otra activa con esa persona (también una perdonada a la que se le
    borró el perdón, T2). Préstamo y adelanto: solo los cierra Cancelar; si se borra la
    cancelación, vuelven a estar activos.
    """
    if deuda.tipo == TipoDeuda.PERSONA:
        if saldo_a(deuda, hoy) <= CERO:
            if deuda.estado == EstadoDeuda.ACTIVA:
                deuda.estado, deuda.fecha_cierre = EstadoDeuda.SALDADA, hoy
        elif deuda.estado in (EstadoDeuda.SALDADA, EstadoDeuda.PERDONADA) and not _hay_otra_activa(
            db, deuda
        ):
            deuda.estado, deuda.fecha_cierre = EstadoDeuda.ACTIVA, None
    db.flush()


def _hay_otra_activa(db: Session, deuda: Deuda) -> bool:
    return db.execute(
        select(Deuda.id).where(
            Deuda.usuario_id == deuda.usuario_id,
            Deuda.sentido == deuda.sentido,
            Deuda.tipo == TipoDeuda.PERSONA,
            Deuda.estado == EstadoDeuda.ACTIVA,
            Deuda.moneda == deuda.moneda,
            Deuda.clave_persona == deuda.clave_persona,
            Deuda.id != deuda.id,
        )
    ).first() is not None


def _monto(valor) -> Decimal:
    monto = Decimal(str(valor)).quantize(CENTAVO)
    if monto <= CERO:
        raise errores.ErrorDeuda(errores.MONTO_CERO)
    return monto


def registrar_pago(
    db: Session,
    deuda: Deuda,
    *,
    monto=None,
    fecha: Optional[date] = None,
    billetera_id: Optional[UUID] = None,
    numero_cuota: Optional[int] = None,
    nota: Optional[str] = None,
    hoy: Optional[date] = None,
) -> MovimientoDeuda:
    """
    Persona: devolución de `monto` (sin tope, P1). Préstamo o adelanto: pago de la cuota
    `numero_cuota` (o de la primera que no tiene pago); sin monto, el del plan.
    """
    hoy = hoy or hoy_argentina()
    frenar_si_es_de_grupo(deuda)
    frenar_si_es_descubierto(deuda)
    _activa(deuda)
    fecha = _fecha_pago(fecha, hoy)
    billetera = _billetera(db, deuda, billetera_id)
    nota = (nota or "").strip()[:300] or None
    if deuda.tipo == TipoDeuda.PERSONA:
        capital = _monto(monto)
        mov = MovimientoDeuda(
            deuda_id=deuda.id, usuario_id=deuda.usuario_id, tipo=TipoMovimientoDeuda.PAGO,
            monto_capital=capital, fecha=fecha, nota=nota,
        )
        deuda.movimientos.append(mov)
        db.add(mov)
        db.flush()
        if billetera is not None:
            if deuda.sentido == SentidoDeuda.DEBES:
                rol, texto = ROL_DEVUELTO, f"Le devolviste a {deuda.nombre}"
            else:
                rol, texto = ROL_COBRADO, f"Te devolvió {deuda.nombre}"
            agregar_transaccion(db, deuda, mov, billetera, rol, capital, fecha, texto, hoy)
        actualizar_estado(db, deuda, hoy)
        return mov

    plan = plan_de_deuda(deuda)
    con_pago = {m.numero_cuota for m in deuda.movimientos if m.numero_cuota is not None}
    if numero_cuota is None:
        libre = next((c for c in plan if c.numero not in con_pago), None)
        if libre is None:
            raise errores.ErrorDeuda(errores.SIN_CUOTAS_PENDIENTES)
        cuota = libre
    else:
        cuota = next((c for c in plan if c.numero == numero_cuota), None)
        if cuota is None:
            raise errores.ErrorDeuda(errores.CUOTA_NO_EXISTE)
        if cuota.numero in con_pago:
            raise errores.ErrorDeuda(errores.CUOTA_YA_PAGA)
    pagado = cuota.total if monto is None else _monto(monto)
    capital, costo = separar_pago(pagado, cuota)
    return anotar_pago_de_cuota(
        db, deuda, cuota, len(plan), capital, costo, fecha, billetera, hoy, nota
    )


def obtener_movimiento(deuda: Deuda, movimiento_id: UUID) -> MovimientoDeuda:
    """Un movimiento de la deuda; 404 si no es de esta deuda."""
    mov = next((m for m in deuda.movimientos if m.id == movimiento_id), None)
    if mov is None:
        raise errores.ErrorDeuda(errores.NO_EXISTE_MOVIMIENTO, 404)
    return mov


def borrar_movimiento_de_deuda(
    db: Session, deuda: Deuda, movimiento_id: UUID, hoy: Optional[date] = None
) -> None:
    """
    Borra un movimiento (y devuelve el saldo que movió). El único alta no se borra: para eso
    se elimina la deuda. Si era la cancelación de un préstamo, vuelve a estar activo y se
    anotan otra vez las cuotas que faltan vencer (las vencidas quedan atrasadas).
    """
    hoy = hoy or hoy_argentina()
    frenar_si_es_de_grupo(deuda)
    frenar_si_es_descubierto(deuda)
    mov = obtener_movimiento(deuda, movimiento_id)
    if mov.tipo == TipoMovimientoDeuda.ALTA:
        altas = [m for m in deuda.movimientos if m.tipo == TipoMovimientoDeuda.ALTA]
        if len(altas) <= 1:
            raise errores.ErrorDeuda(errores.UNICA_ALTA)
    era_cancelacion = mov.nota == NOTA_CANCELACION and deuda.tipo != TipoDeuda.PERSONA
    borrar_movimiento(db, mov)
    if era_cancelacion and deuda.estado == EstadoDeuda.SALDADA:
        deuda.estado, deuda.fecha_cierre = EstadoDeuda.ACTIVA, None
        programar_cuotas(db, deuda, _billetera(db, deuda, None), hoy, solo_futuras=True)
    actualizar_estado(db, deuda, hoy)


def marcar_no_pagada(db: Session, deuda: Deuda, numero: int, hoy: Optional[date] = None) -> None:
    """
    La cuota `numero` no se pagó: se borra su pago (devolviendo el saldo) y queda atrasada.
    Solo cuotas que ya vencieron.
    """
    hoy = hoy or hoy_argentina()
    frenar_si_es_de_grupo(deuda)
    frenar_si_es_descubierto(deuda)
    _activa(deuda)
    if not any(c.numero == numero for c in plan_de_deuda(deuda)):
        raise errores.ErrorDeuda(errores.CUOTA_NO_EXISTE)
    mov = next(
        (
            m for m in deuda.movimientos
            if m.tipo == TipoMovimientoDeuda.PAGO and m.numero_cuota == numero
        ),
        None,
    )
    if mov is None:
        raise errores.ErrorDeuda(errores.CUOTA_NO_PAGA)
    if mov.fecha > hoy:
        raise errores.ErrorDeuda(errores.CUOTA_NO_VENCIO)
    borrar_movimiento(db, mov)
    db.flush()


def cancelar_antes(
    db: Session,
    deuda: Deuda,
    *,
    monto=None,
    fecha: Optional[date] = None,
    billetera_id: Optional[UUID] = None,
    hoy: Optional[date] = None,
) -> Optional[MovimientoDeuda]:
    """
    Termina la deuda antes. Préstamo y adelanto: se borran los débitos automáticos posteriores
    a la fecha y se paga lo que falta devolver (sin monto, eso; con monto mayor, la diferencia
    es costo; con monto menor, se cierra igual: la cuenta era estimada). Persona: devuelve todo
    lo que falta. Si no falta nada, solo se cierra.
    """
    hoy = hoy or hoy_argentina()
    frenar_si_es_de_grupo(deuda)
    frenar_si_es_descubierto(deuda)
    _activa(deuda)
    fecha = _fecha_pago(fecha, hoy)
    billetera = _billetera(db, deuda, billetera_id)
    if deuda.tipo == TipoDeuda.PERSONA:
        falta = saldo_a(deuda, fecha)
        if falta <= CERO:
            actualizar_estado(db, deuda, hoy)
            return None
        return registrar_pago(
            db, deuda, monto=falta, fecha=fecha, billetera_id=billetera_id, hoy=hoy
        )

    for mov in [m for m in deuda.movimientos if es_automatico(m) and m.fecha > fecha]:
        borrar_movimiento(db, mov)
    falta = saldo_a(deuda, fecha)
    pagado = falta if monto is None else _monto(monto)
    mov = None
    if pagado > CERO:
        capital = min(pagado, max(falta, CERO))
        costo = pagado - capital
        mov = MovimientoDeuda(
            deuda_id=deuda.id, usuario_id=deuda.usuario_id, tipo=TipoMovimientoDeuda.PAGO,
            monto_capital=capital, monto_costo=costo, fecha=fecha, nota=NOTA_CANCELACION,
        )
        deuda.movimientos.append(mov)
        db.add(mov)
        db.flush()
        if billetera is not None:
            que = "adelanto de sueldo" if deuda.tipo == TipoDeuda.ADELANTO_SUELDO else "préstamo"
            texto = f"cancelación del {que} de {deuda.nombre}"
            agregar_transaccion(
                db, deuda, mov, billetera, ROL_DEVUELTO, capital, fecha, f"C{texto[1:]}", hoy
            )
            agregar_transaccion(
                db, deuda, mov, billetera, ROL_COSTO, costo, fecha, f"Costo de la {texto}", hoy
            )
    deuda.estado, deuda.fecha_cierre = EstadoDeuda.SALDADA, fecha
    db.flush()
    return mov
