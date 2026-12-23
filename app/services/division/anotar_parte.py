"""
Enganchar una parte de una transferencia o gasto existente como pase de un grupo (7.14 D2, E4).

La transacción original no se toca ni se marca. En su cuenta y con su fecha se crean dos filas
marcadas de neto cero: un espejo tipo "parte" por -m (mismo tipo, categoría y subcategoría) y la
fila del pase (ROL_COBRADO o ROL_DEVUELTO por +m). Así de un ingreso de 10000 con 3000 del grupo
quedan 7000 de ingreso; de un gasto de 10000 con 2000 del grupo quedan 8000 de gasto.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.division import ANOTACION_ANOTADO, AnotacionDivision, PaseDivision
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    TipoTransaccion,
    Transaccion,
)
from app.services.definiciones_service import (
    Naturaleza,
    cond_espejo_de,
    cond_parte_de,
    es_billetera_de_inversion,
    naturaleza,
)
from app.services.deudas import deudas_de_grupo
from app.services.division import anotar_cuentas as ac, errores
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision
from app.services.fila_manual_service import crear_fila_manual


def sirve_para_parte(db: Session, tx: Transaccion, sale: bool) -> bool:
    """Como sirve_para_pase, pero admite que ya tenga partes marcadas de grupos."""
    b = db.get(Billetera, tx.billetera_id)
    tiene_otro_espejo = (
        db.execute(
            select(Transaccion.id).where(
                cond_espejo_de(tx.id),
                or_(
                    Transaccion.tipo_espejo != "parte",
                    Transaccion.anotacion_division_id.is_(None),
                ),
            )
        ).first()
        is not None
    )
    return not (
        tx.tipo != (TipoTransaccion.EGRESO if sale else TipoTransaccion.INGRESO)
        or tx.estado_verificacion not in (None, EstadoVerificacionTransaccion.CONFIRMADA)
        or tx.rol_deuda is not None
        or tx.movimiento_deuda_id is not None
        or tx.anotacion_division_id is not None
        or naturaleza(tx) not in (Naturaleza.EGRESO, Naturaleza.INGRESO)
        or tx.grupo_cuotas_id is not None
        or tx.tarjeta_id is not None
        or tx.metodo_pago == MetodoPago.CREDITO
        or tiene_otro_espejo
        or b is None
        or es_billetera_de_inversion(b)
    )


def usado_en_partes_grupo(db: Session, tx: Transaccion) -> Decimal:
    """Suma de las partes de grupos ya colgadas de esta transacción."""
    montos = db.scalars(
        select(Transaccion.monto).where(
            cond_parte_de(tx.id), Transaccion.anotacion_division_id.is_not(None)
        )
    ).all()
    return sum((abs(Decimal(str(m))) for m in montos), CERO).quantize(CENTAVO)


def validar_para_parte(
    db: Session, usuario_id: UUID, tx_id: UUID, pase: PaseDivision, soy_de: bool
) -> tuple[Transaccion, Decimal]:
    """Valida que `tx_id` sirva para tomar una parte del pase y devuelve (tx, ya_usado)."""
    tx = db.execute(
        select(Transaccion).where(Transaccion.id == tx_id, Transaccion.usuario_id == usuario_id)
    ).scalar_one_or_none()
    if tx is None:
        raise ErrorDivision(errores.PAGO_NO_EXISTE, 404)
    if (
        not sirve_para_parte(db, tx, sale=soy_de)
        or ac.valor_enum(tx.moneda) != ac.valor_enum(pase.moneda)
    ):
        raise ErrorDivision(errores.PLATA_NO_SIRVE, 400)
    usado = usado_en_partes_grupo(db, tx)
    libre = (Decimal(str(tx.monto)).quantize(CENTAVO) - usado).quantize(CENTAVO)
    monto = Decimal(str(pase.monto)).quantize(CENTAVO)
    if monto > libre:
        raise ErrorDivision(errores.PARTE_GRANDE, 400)
    return tx, usado


def anotar_parte_pase(
    db: Session,
    pase: PaseDivision,
    anot: AnotacionDivision,
    deuda,
    mov,
    tx: Transaccion,
    rol: str,
    monto: Decimal,
    desc_pase: str,
    hoy: date,
) -> None:
    """Crea el espejo 'parte' (-m) y la fila del pase (+m) de neto cero en la cuenta de `tx`."""
    billetera = db.get(Billetera, tx.billetera_id)
    ahora = datetime.now(timezone.utc)
    desc_base = (tx.descripcion or "").strip()
    desc_espejo = f"Parte del grupo: {desc_base}" if desc_base else "Parte del grupo"
    crear_fila_manual(
        db,
        tx.usuario_id,
        billetera,
        tipo=tx.tipo,
        monto=-monto,
        moneda=pase.moneda,
        fecha=tx.fecha,
        descripcion=desc_espejo,
        categoria_id=tx.categoria_id,
        subcategoria_id=tx.subcategoria_id,
        hoy=hoy,
        anotacion_id=anot.id,
        reintegro_de_id=tx.id,
        tipo_espejo="parte",
        cuenta_como_gasto=(tx.tipo == TipoTransaccion.EGRESO),
        fecha_creacion=ahora,
    )
    tx_pase = deudas_de_grupo.agregar_fila(
        db, deuda, mov, billetera, rol, monto, tx.fecha, desc_pase, hoy
    )
    if tx_pase is not None:
        tx_pase.anotacion_division_id = anot.id
        tx_pase.fecha_creacion = ahora + timedelta(microseconds=1)
        anot.transaccion_id = tx_pase.id
    anot.transaccion_creada = True
    anot.cuenta_id = tx.billetera_id
    anot.datos_pago = {"transaccion_id": str(tx.id), "parte": True}
    anot.estado = ANOTACION_ANOTADO
    db.flush()
