"""
Cobros desde "¿Qué es esta plata?" (7.1 T2, Te deben).

"Me devolvió plata que me debía": una plata que entró a una billetera pasa a ser lo que te
devolvió una persona; deja de ser ingreso y baja lo que te debe (de más no se frena, P1). Si no
estaba anotado lo que le prestaste, se anota en ese momento (la gente no anota todo) y queda
saldada. Se puede deshacer: vuelve a ser un ingreso (Otros > Cobros de personas).
Las otras opciones de la pregunta siguen en que_es_plata_service.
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
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.services.definiciones_service import (
    Naturaleza,
    es_billetera_de_inversion,
    es_devolucion_parte,
    naturaleza,
)
from app.services.deudas import errores
from app.services.deudas.deudas_de_grupo import frenar_si_es_de_grupo
from app.services.deudas.pagos import actualizar_estado, obtener_deuda
from app.services.deudas.te_deben import (
    CENTAVO,
    anotar_alta,
    confirmada,
    deuda_te_debe,
    nombre_limpio,
    transaccion_de,
    valor_de,
)
from app.utils.fecha import hoy_argentina

NOTA_SIN_ANOTAR = "Lo prestado no estaba anotado"


def _ingreso_cobrable(db: Session, tx: Transaccion) -> None:
    """Plata que entró a una billetera común (también la que figuraba como parte de un gasto)."""
    if tx.movimiento_deuda_id is not None:
        raise errores.ErrorDeuda(errores.YA_ES_DE_DEUDA)
    if tx.anotacion_division_id is not None or db.execute(
        select(Transaccion.id)
        .where(
            Transaccion.reintegro_de_id == tx.id,
            Transaccion.tipo_espejo == "parte",
            Transaccion.anotacion_division_id.is_not(None),
        )
        .limit(1)
    ).first() is not None:
        raise errores.ErrorDeuda(errores.DE_GRUPO)
    billetera = db.get(Billetera, tx.billetera_id)
    if (
        naturaleza(tx) not in (Naturaleza.INGRESO, Naturaleza.DEVOLUCION_PARTE)
        or not confirmada(tx)
        or billetera is None
        or es_billetera_de_inversion(billetera)
    ):
        raise errores.ErrorDeuda(errores.SOLO_INGRESO)


def cobrar_con_transaccion(
    db: Session,
    usuario: Usuario,
    transaccion_id: UUID,
    *,
    deuda_id: Optional[UUID] = None,
    nombre: Optional[str] = None,
    hoy: Optional[date] = None,
) -> Deuda:
    """
    "Me devolvió plata que me debía": la plata que entró pasa a ser la devolución de la persona
    elegida (o la de ese nombre). Deja de ser ingreso y baja lo que te debe (de más no se
    frena, P1). Si no había nada anotado con esa persona, se anota lo prestado y queda saldada.
    """
    from app.services.que_es_plata_service import revertir_parte

    hoy = hoy or hoy_argentina()
    tx = transaccion_de(db, usuario.id, transaccion_id)
    _ingreso_cobrable(db, tx)
    if es_devolucion_parte(tx):
        revertir_parte(db, tx)
        db.flush()
    monto = Decimal(str(tx.monto)).quantize(CENTAVO)
    if deuda_id is not None:
        deuda = obtener_deuda(db, usuario.id, deuda_id)
        frenar_si_es_de_grupo(deuda)
        if deuda.sentido != SentidoDeuda.TE_DEBEN or deuda.tipo != TipoDeuda.PERSONA:
            raise errores.ErrorDeuda(errores.SOLO_TE_DEBEN)
        if deuda.estado != EstadoDeuda.ACTIVA:
            raise errores.ErrorDeuda(errores.YA_CERRADA)
        if valor_de(deuda.moneda) != valor_de(tx.moneda):
            raise errores.ErrorDeuda(errores.CUENTA_MONEDA)
    elif nombre is not None and nombre.strip():
        nombre = nombre_limpio(nombre)
        deuda = deuda_te_debe(db, usuario.id, nombre, tx.moneda, tx.fecha, tx.billetera_id)
        if not deuda.movimientos:
            anotar_alta(db, deuda, monto, tx.fecha, NOTA_SIN_ANOTAR)
    else:
        raise errores.ErrorDeuda(errores.FALTA_A_QUIEN)

    mov = MovimientoDeuda(
        deuda_id=deuda.id, usuario_id=deuda.usuario_id, tipo=TipoMovimientoDeuda.PAGO,
        monto_capital=monto, fecha=tx.fecha,
    )
    deuda.movimientos.append(mov)
    db.add(mov)
    db.flush()
    tx.movimiento_deuda_id = mov.id
    tx.rol_deuda = ROL_COBRADO
    tx.categoria_id = None
    tx.subcategoria_id = None
    if deuda.billetera_id is None:
        deuda.billetera_id = tx.billetera_id
    db.flush()
    actualizar_estado(db, deuda, hoy)
    return deuda


def deshacer_cobro(
    db: Session, usuario: Usuario, transaccion_id: UUID, hoy: Optional[date] = None
) -> Optional[UUID]:
    """
    La plata que figuraba como devolución vuelve a ser un ingreso (Otros > Cobros de personas)
    y la deuda vuelve a como estaba. Si la deuda solo tenía lo anotado por ese cobro, se borra.
    Devuelve la deuda que queda (o None si se borró).
    """
    from app.services.que_es_plata_service import revertir_parte

    hoy = hoy or hoy_argentina()
    tx = transaccion_de(db, usuario.id, transaccion_id)
    if tx.rol_deuda != ROL_COBRADO or tx.movimiento_deuda_id is None:
        raise errores.ErrorDeuda(errores.NO_ES_COBRO)
    mov = db.get(MovimientoDeuda, tx.movimiento_deuda_id)
    deuda = mov.deuda
    frenar_si_es_de_grupo(deuda)
    tx.movimiento_deuda_id = None
    tx.rol_deuda = None
    revertir_parte(db, tx)
    db.flush()
    if mov in deuda.movimientos:
        deuda.movimientos.remove(mov)
    db.delete(mov)
    db.flush()
    sin_anotar = [m for m in deuda.movimientos if m.nota == NOTA_SIN_ANOTAR]
    if sin_anotar and len(deuda.movimientos) == len(sin_anotar):
        for m in sin_anotar:
            deuda.movimientos.remove(m)
            db.delete(m)
        db.delete(deuda)
        db.flush()
        return None
    actualizar_estado(db, deuda, hoy)
    return deuda.id
