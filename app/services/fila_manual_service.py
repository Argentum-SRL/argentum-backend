"""
Alta de una fila de relleno marcada por un grupo (7.14 D2): la usan división y reintegros.

Hace flush y nunca commit; el saldo se mueve por aplicar_impacto_saldo con la cuenta bloqueada.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.services import presupuesto_service
from app.services.saldo_billetera_service import aplicar_impacto_saldo, bloquear_billeteras


def crear_fila_manual(
    db: Session,
    usuario_id: UUID,
    billetera: Billetera,
    *,
    tipo: TipoTransaccion,
    monto: Decimal,
    moneda: Moneda,
    fecha: date,
    descripcion: str,
    categoria_id: Optional[UUID],
    subcategoria_id: Optional[UUID],
    hoy: date,
    anotacion_id: UUID,
    reintegro_de_id: Optional[UUID] = None,
    tipo_espejo: Optional[str] = None,
    grupo_cuotas_id: Optional[UUID] = None,
    cuenta_como_gasto: bool = True,
    fecha_creacion: Optional[datetime] = None,
    presupuesto_id: Optional[UUID] = None,
    excluir_presupuestos: bool = False,
) -> Transaccion:
    """Crea una transacción manual confirmada y marcada; mueve saldo y presupuesto si <= hoy."""
    bloqueadas = bloquear_billeteras(db, [billetera.id], usuario_id)
    cuenta = bloqueadas.get(billetera.id) or billetera
    if cuenta.es_efectivo:
        metodo = MetodoPago.EFECTIVO
    else:
        metodo = MetodoPago.TRANSFERENCIA if tipo == TipoTransaccion.INGRESO else MetodoPago.DEBITO

    tx = Transaccion(
        usuario_id=usuario_id, tipo=tipo, monto=monto, moneda=moneda, fecha=fecha,
        descripcion=descripcion[:300], categoria_id=categoria_id, subcategoria_id=subcategoria_id,
        metodo_pago=metodo, billetera_id=cuenta.id, tarjeta_id=None, es_padre_cuotas=False,
        es_cuota_hija=False, grupo_cuotas_id=grupo_cuotas_id, origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA, saldo_aplicado=False,
        reintegro_de_id=reintegro_de_id, tipo_espejo=tipo_espejo,
        anotacion_division_id=anotacion_id,
        fecha_creacion=fecha_creacion or datetime.now(timezone.utc),
        presupuesto_id=presupuesto_id, excluir_presupuestos=excluir_presupuestos,
    )
    db.add(tx)
    if fecha <= hoy:
        impacto = monto if tipo == TipoTransaccion.INGRESO else -monto
        aplicar_impacto_saldo(cuenta, impacto, fecha)
        tx.saldo_aplicado = True
    db.flush()
    if cuenta_como_gasto and fecha <= hoy:
        presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=False, commit=False)
    return tx
