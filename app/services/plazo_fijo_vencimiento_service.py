# -*- coding: utf-8 -*-
"""
Plazo fijo vencido: renovarlo o pasar la plata a la cuenta (decisión 7A, fase_vc4d).

Al vencer, el banco paga el capital más el interés. Si la persona lo renovó, el plazo
fijo sigue con el total (capital más interés) desde el día que venció y por los mismos
días (o los que diga). Si volvió a la cuenta, el total pasa a la cuenta de día a día de
la misma billetera en esa moneda y el plazo fijo queda archivado.
El interés se anota como rendimiento de la cuenta del plazo fijo, igual que en la web.
Lo usa WhatsApp; la web (V6) puede usar las mismas funciones.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.usuario import Moneda
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    contenedores_service,
    cuentas_service,
    plazo_fijo_service,
    rendimiento_billetera_service,
    transferencia_service,
)
from app.services.billetera_alta_service import crear_cuenta_wpp
from app.utils.fecha import TZ_ARGENTINA

CERO = Decimal("0")


def total_al_vencer(db: Session, pf: Billetera, hoy: date) -> Decimal:
    """Lo que paga el plazo fijo al vencer (capital más interés); sin dato, el saldo."""
    saldo = Decimal(str(pf.saldo_actual or 0))
    res = plazo_fijo_service.cobro_de_cuenta(db, pf, hoy)
    if res is None or res.total < saldo:
        return saldo
    return res.total


def _cobrar_interes(
    db: Session, usuario_id: UUID, pf: Billetera, total: Decimal
) -> Decimal:
    """Anota como rendimiento la diferencia entre el total y el saldo (si es mayor)."""
    interes = Decimal(str(total)) - Decimal(str(pf.saldo_actual or 0))
    if interes <= CERO:
        return CERO
    fecha = datetime.combine(pf.pf_fecha_vencimiento, time(12, 0), tzinfo=TZ_ARGENTINA)
    rendimiento_billetera_service.confirmar_rendimiento(
        db, usuario_id, pf.id, monto=interes, fecha=fecha, commit=False
    )
    return interes


def renovar(
    db: Session,
    usuario_id: UUID,
    pf: Billetera,
    hoy: date,
    dias: int | None = None,
    tna: Decimal | None = None,
    commit: bool = True,
) -> Billetera:
    """
    Renueva un plazo fijo vencido con el total cobrado: empieza el día que venció y
    dura los mismos días (o los que se pasen); la tasa sigue igual salvo que se pase otra.
    """
    if not plazo_fijo_service.plazo_fijo_vencido(pf, hoy):
        raise ValueError("El plazo fijo todavía no venció.")
    _cobrar_interes(db, usuario_id, pf, total_al_vencer(db, pf, hoy))
    vencio = pf.pf_fecha_vencimiento
    dias_antes = (vencio - pf.pf_fecha_constitucion).days
    pf.pf_monto = Decimal(str(pf.saldo_actual))
    pf.pf_fecha_constitucion = vencio
    pf.pf_fecha_vencimiento = vencio + timedelta(days=dias or dias_antes)
    if tna is not None:
        pf.tna = Decimal(str(tna))
    if commit:
        db.commit()
        db.refresh(pf)
    else:
        db.flush()
    return pf


def cuenta_de_vuelta(
    db: Session, usuario_id: UUID, pf: Billetera, commit: bool = False
) -> Billetera:
    """
    Cuenta de día a día de la misma billetera y moneda que recibe la plata; si no hay,
    la crea sin saldo (el banco siempre tiene una caja de ahorro para el plazo fijo).
    """
    destino = cuentas_service.cuenta_para_movimiento(
        db, usuario_id, pf.contenedor_id, pf.moneda
    )
    if destino is not None:
        return destino
    nombre = "Dólares" if pf.moneda == Moneda.USD else "Pesos"
    return crear_cuenta_wpp(
        db,
        usuario_id,
        nombre,
        pf.moneda,
        pf.entidad_id,
        contenedor_id=pf.contenedor_id,
        commit=commit,
    )


def pasar_a_cuenta(
    db: Session,
    usuario_id: UUID,
    pf: Billetera,
    hoy: date,
    total: Decimal | None = None,
    commit: bool = True,
) -> tuple[Billetera, Decimal]:
    """
    El plazo fijo volvió a la cuenta: anota el interés, pasa el total a la cuenta de día
    a día de esa billetera (el día que venció) y archiva el plazo fijo. Si la persona dice
    cuánto le volvió y es más que el saldo, se usa ese total.
    """
    if not plazo_fijo_service.plazo_fijo_vencido(pf, hoy):
        raise ValueError("El plazo fijo todavía no venció.")
    calculado = total_al_vencer(db, pf, hoy)
    final = Decimal(str(total)) if total is not None and total > calculado else calculado
    _cobrar_interes(db, usuario_id, pf, final)
    destino = cuenta_de_vuelta(db, usuario_id, pf)
    monto = Decimal(str(pf.saldo_actual))
    transferencia_service.crear_transferencia(
        db,
        usuario_id,
        TransferenciaInternaCreate(
            billetera_origen_id=pf.id,
            billetera_destino_id=destino.id,
            monto=monto,
            moneda=pf.moneda,
            fecha=pf.pf_fecha_vencimiento,
            notas=None,
        ),
        commit=False,
    )
    contenedores_service.separar_meta_si_corresponde(db, usuario_id, pf.id)
    pf.estado = EstadoBilletera.ARCHIVADA
    if commit:
        db.commit()
        db.refresh(destino)
    else:
        db.flush()
    return destino, monto
