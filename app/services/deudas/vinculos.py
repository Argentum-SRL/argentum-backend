"""
Transacciones de una deuda (7.1 T1): la plata que entra o sale de una cuenta por una deuda.

Cada movimiento de deuda puede tener transacciones vinculadas (transacciones.movimiento_deuda_id
y rol_deuda). La parte de la deuda (pedido, devuelto) no es gasto ni ingreso; el costo de una
cuota (interés e IVA) es gasto en Banco > Intereses. Lo decide definiciones_service.

El saldo de la cuenta se mueve siempre por la puerta única (aplicar_impacto_saldo): con fecha
de hoy o anterior, ahora; con fecha futura, lo mueve el job de las 00:05
(saldo_programado_service), igual que las cuotas sin tarjeta. Nunca se frena por falta de saldo
(P1): la cuenta puede quedar en negativo.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, TipoCategoria
from app.models.deuda import ROL_COBRADO, ROL_COSTO, ROL_PEDIDO, ROL_PERDON, Deuda, MovimientoDeuda
from app.models.division import AnotacionDivision
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.services.definiciones_service import es_billetera_de_inversion
from app.services.deudas import errores
from app.services.plazo_fijo_service import es_plazo_fijo
from app.services.presupuesto_service import registrar_impacto_presupuesto
from app.services.saldo_billetera_service import aplicar_impacto_saldo
from app.services.transaccion_de_grupo import quitar_fila_marcada

CERO = Decimal("0.00")
_ROLES_QUE_ENTRAN = (ROL_PEDIDO, ROL_COBRADO)


def _valor(enum_o_texto) -> str:
    return enum_o_texto.value if hasattr(enum_o_texto, "value") else str(enum_o_texto)


def cuenta_de(db: Session, usuario_id: UUID, billetera_id: UUID, moneda) -> Billetera:
    """La cuenta de la persona para una deuda; frena si no es suya o no puede mover plata."""
    billetera = db.execute(
        select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == usuario_id)
    ).scalar_one_or_none()
    if billetera is None:
        raise errores.ErrorDeuda(errores.NO_EXISTE_CUENTA, 404)
    if _valor(billetera.estado) == EstadoBilletera.ARCHIVADA.value:
        raise errores.ErrorDeuda(errores.CUENTA_ARCHIVADA)
    if es_plazo_fijo(billetera):
        raise errores.ErrorDeuda(errores.CUENTA_PLAZO_FIJO)
    if es_billetera_de_inversion(billetera):
        raise errores.ErrorDeuda(errores.CUENTA_INVERSION)
    if _valor(billetera.moneda) != _valor(moneda):
        raise errores.ErrorDeuda(errores.CUENTA_MONEDA)
    return billetera


def categoria_intereses(db: Session) -> tuple[Optional[UUID], Optional[UUID]]:
    """Banco > Intereses (categoría de gasto), donde va el costo de cada cuota."""
    banco = db.execute(
        select(Categoria).where(
            Categoria.nombre.ilike("Banco"), Categoria.tipo == TipoCategoria.EGRESO
        )
    ).scalars().first()
    if banco is None:
        return None, None
    intereses = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == banco.id, Subcategoria.nombre.ilike("Intereses")
        )
    ).scalars().first()
    return banco.id, (intereses.id if intereses is not None else None)


def categoria_otros(
    db: Session, subcategoria: str, tipo: TipoCategoria
) -> tuple[Optional[UUID], Optional[UUID]]:
    """Otros > `subcategoria` del lado pedido (gasto o ingreso), donde va lo perdonado."""
    otros = db.execute(
        select(Categoria).where(Categoria.nombre.ilike("Otros"), Categoria.tipo == tipo)
    ).scalars().first()
    if otros is None:
        return None, None
    sub = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == otros.id, Subcategoria.nombre.ilike(subcategoria)
        )
    ).scalars().first()
    return otros.id, (sub.id if sub is not None else None)


def agregar_transaccion(
    db: Session,
    deuda: Deuda,
    mov: MovimientoDeuda,
    billetera: Billetera,
    rol: str,
    monto: Decimal,
    fecha: date,
    descripcion: str,
    hoy: date,
    origen: OrigenTransaccion = OrigenTransaccion.MANUAL,
    entra: Optional[bool] = None,
    categoria: tuple[Optional[UUID], Optional[UUID]] = (None, None),
) -> Optional[Transaccion]:
    """
    Agrega la transacción de un movimiento de deuda y mueve el saldo si la fecha ya llegó.
    Un monto en cero no genera transacción. `entra` solo hace falta en el perdón (puede ser
    ingreso o egreso); `categoria` es la del perdón (Otros > Regalos o Ayuda familiar).
    """
    if monto <= CERO:
        return None
    if entra is None:
        entra = rol in _ROLES_QUE_ENTRAN
    if billetera.es_efectivo:
        metodo = MetodoPago.EFECTIVO
    else:
        metodo = MetodoPago.TRANSFERENCIA if entra else MetodoPago.DEBITO
    categoria_id, subcategoria_id = categoria
    if rol == ROL_COSTO:
        categoria_id, subcategoria_id = categoria_intereses(db)
    tx = Transaccion(
        usuario_id=deuda.usuario_id,
        tipo=TipoTransaccion.INGRESO if entra else TipoTransaccion.EGRESO,
        monto=monto,
        moneda=deuda.moneda,
        fecha=fecha,
        descripcion=descripcion[:300],
        categoria_id=categoria_id,
        subcategoria_id=subcategoria_id,
        metodo_pago=metodo,
        billetera_id=billetera.id,
        origen=origen,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        movimiento_deuda_id=mov.id,
        rol_deuda=rol,
        saldo_aplicado=False,
    )
    db.add(tx)
    if fecha <= hoy:
        aplicar_impacto_saldo(billetera, monto if entra else -monto, fecha)
        tx.saldo_aplicado = True
    db.flush()
    if not entra and fecha <= hoy and rol in (ROL_COSTO, ROL_PERDON):
        # 7.1 T4b: el costo de una cuota y lo perdonado son gasto: avisan del presupuesto como
        # cualquier gasto (la parte de la deuda no es gasto y no cuenta en ninguno).
        registrar_impacto_presupuesto(db, tx, commit=False)
    return tx


def transacciones_de(db: Session, mov: MovimientoDeuda) -> list[Transaccion]:
    """Transacciones vinculadas a un movimiento de deuda."""
    return list(
        db.execute(
            select(Transaccion).where(Transaccion.movimiento_deuda_id == mov.id)
        ).scalars().all()
    )


def _impacto(tx: Transaccion, monto: Decimal) -> Decimal:
    return monto if tx.tipo == TipoTransaccion.INGRESO else -monto


def cambiar_monto(db: Session, tx: Transaccion, nuevo: Decimal) -> None:
    """Cambia el monto de una transacción de deuda; si ya movió el saldo, mueve la diferencia."""
    viejo = Decimal(str(tx.monto))
    if nuevo == viejo:
        return
    if tx.saldo_aplicado:
        billetera = db.get(Billetera, tx.billetera_id)
        if billetera is not None:
            aplicar_impacto_saldo(billetera, _impacto(tx, nuevo - viejo), tx.fecha)
    tx.monto = nuevo


def quitar_transaccion(db: Session, tx: Transaccion) -> None:
    """Borra una transacción de deuda; si ya movió el saldo, lo devuelve."""
    if tx.saldo_aplicado:
        billetera = db.get(Billetera, tx.billetera_id)
        if billetera is not None:
            aplicar_impacto_saldo(billetera, -_impacto(tx, Decimal(str(tx.monto))), tx.fecha)
    db.delete(tx)


def _quitar_relleno_de_grupo(db: Session, marcas: set[UUID]) -> None:
    """
    Lo que un grupo ya borrado había sumado al lado de la deuda (partes de otros, mi gasto) se va
    con ella: así la cuenta queda bien (7.14 D2). La compra nunca se toca.
    """
    for anot in db.execute(
        select(AnotacionDivision).where(AnotacionDivision.id.in_(marcas))
    ).scalars().all():
        for tx in db.execute(
            select(Transaccion).where(Transaccion.anotacion_division_id == anot.id)
        ).scalars().all():
            if tx.id != anot.transaccion_id:
                quitar_fila_marcada(db, tx)
        anot.movimiento_deuda_id = None


def borrar_movimiento(db: Session, mov: MovimientoDeuda) -> None:
    """Borra un movimiento de deuda con sus transacciones (devolviendo el saldo que movieron)."""
    # Con varios medios de pago, lo de más está en la anotación del movimiento (7.14 D2).
    marcas: set[UUID] = set(
        db.scalars(
            select(AnotacionDivision.id).where(AnotacionDivision.movimiento_deuda_id == mov.id)
        ).all()
    )
    for tx in transacciones_de(db, mov):
        if tx.anotacion_division_id is not None:
            marcas.add(tx.anotacion_division_id)
        quitar_transaccion(db, tx)
    db.flush()
    if marcas:
        _quitar_relleno_de_grupo(db, marcas)
    db.flush()
    deuda = mov.deuda
    if deuda is not None and mov in deuda.movimientos:
        deuda.movimientos.remove(mov)
    db.delete(mov)
    db.flush()


def renombrar_transacciones(db: Session, deuda: Deuda, viejo: str, nuevo: str) -> None:
    """Cambia el nombre de la deuda en la descripción de sus transacciones."""
    if not viejo or viejo == nuevo:
        return
    ids = [m.id for m in deuda.movimientos]
    if not ids:
        return
    for tx in db.execute(
        select(Transaccion).where(Transaccion.movimiento_deuda_id.in_(ids))
    ).scalars():
        if viejo in (tx.descripcion or ""):
            tx.descripcion = tx.descripcion.replace(viejo, nuevo)[:300]
