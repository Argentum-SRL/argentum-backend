"""
Puente de deudas para grupos de división de gastos (7.14 D2).

Una sola deuda por usuario, grupo y moneda: tipo persona, sentido te_deben guardado siempre,
estado activa siempre, clave_persona NULL y nombre "Grupo {nombre del grupo}". El lado real
(Te deben o Debés) lo decide resumen.py según el signo de la suma de sus movimientos.

Este módulo no importa nada de app.services.division.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.deuda import (
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.services.deudas import errores, vinculos
from app.services.saldo_billetera_service import bloquear_billeteras
from app.utils.nombres import clave_de_persona

CERO = Decimal("0.00")
CENTAVO = Decimal("0.01")


def _nombre_deuda(nombre_grupo: str) -> str:
    return f"Grupo {nombre_grupo}".strip()[:120]


def frenar_si_es_de_grupo(deuda: Deuda) -> None:
    """Frena escrituras desde Deudas sobre una deuda que pertenece a un grupo."""
    if deuda.grupo_division_id is not None:
        raise errores.ErrorDeuda(errores.DE_GRUPO)


def buscar_deuda_de_grupo(
    db: Session, usuario_id: UUID, grupo_id: UUID, moneda: Moneda
) -> Optional[Deuda]:
    """Devuelve la deuda del grupo para ese usuario y moneda, o None si no existe."""
    return db.execute(
        select(Deuda).where(
            Deuda.usuario_id == usuario_id,
            Deuda.grupo_division_id == grupo_id,
            Deuda.moneda == moneda,
        )
    ).scalar_one_or_none()


def deuda_de_grupo(
    db: Session,
    usuario_id: UUID,
    grupo_id: UUID,
    nombre_grupo: str,
    moneda: Moneda,
    fecha: date,
) -> Deuda:
    """Busca o crea la deuda del grupo para ese usuario y moneda. No hace commit."""
    deuda = buscar_deuda_de_grupo(db, usuario_id, grupo_id, moneda)
    if deuda is not None:
        if fecha < deuda.fecha_inicio:
            deuda.fecha_inicio = fecha
        return deuda
    deuda = Deuda(
        usuario_id=usuario_id,
        sentido=SentidoDeuda.TE_DEBEN,
        tipo=TipoDeuda.PERSONA,
        estado=EstadoDeuda.ACTIVA,
        nombre=_nombre_deuda(nombre_grupo),
        clave_persona=None,
        moneda=moneda,
        grupo_division_id=grupo_id,
        fecha_inicio=fecha,
    )
    db.add(deuda)
    db.flush()
    return deuda


def mover(
    db: Session,
    deuda: Deuda,
    delta: Decimal,
    fecha: date,
    nota: Optional[str] = None,
) -> Optional[MovimientoDeuda]:
    """
    Anota un movimiento con signo sobre la deuda del grupo:
    delta > 0 -> ALTA por delta; delta < 0 -> PAGO por |delta|; delta == 0 -> None.
    """
    monto = Decimal(str(delta)).quantize(CENTAVO)
    if monto == CERO:
        return None
    if monto > CERO:
        tipo = TipoMovimientoDeuda.ALTA
        capital = monto
    else:
        tipo = TipoMovimientoDeuda.PAGO
        capital = -monto
    if fecha < deuda.fecha_inicio:
        deuda.fecha_inicio = fecha
    mov = MovimientoDeuda(
        deuda_id=deuda.id,
        usuario_id=deuda.usuario_id,
        tipo=tipo,
        monto_capital=capital,
        fecha=fecha,
        nota=(nota or "").strip()[:300] or None,
    )
    deuda.movimientos.append(mov)
    db.add(mov)
    db.flush()
    return mov


def agregar_fila(
    db: Session,
    deuda: Deuda,
    mov: MovimientoDeuda,
    billetera: Billetera,
    rol: str,
    monto: Decimal,
    fecha: date,
    descripcion: str,
    hoy: date,
    entra: Optional[bool] = None,
    categoria: tuple[Optional[UUID], Optional[UUID]] = (None, None),
) -> Optional[Transaccion]:
    """Crea una transacción ligada al movimiento de deuda, bloqueando antes la cuenta."""
    bloqueadas = bloquear_billeteras(db, [billetera.id], deuda.usuario_id)
    cuenta = bloqueadas.get(billetera.id) or billetera
    return vinculos.agregar_transaccion(
        db, deuda, mov, cuenta, rol, monto, fecha, descripcion, hoy,
        entra=entra, categoria=categoria,
    )


def quitar_movimiento(db: Session, mov: MovimientoDeuda) -> None:
    """
    Borra el movimiento de la deuda del grupo (las filas las quita quien llama). Si la deuda
    se queda sin movimientos, se borra sola salvo que tenga fecha_acordada, nota o cuenta.
    """
    deuda = db.get(Deuda, mov.deuda_id)
    if deuda is not None and mov in deuda.movimientos:
        deuda.movimientos.remove(mov)
    db.delete(mov)
    db.flush()
    if deuda is None or deuda.grupo_division_id is None:
        return
    quedan = db.execute(
        select(MovimientoDeuda.id).where(MovimientoDeuda.deuda_id == deuda.id).limit(1)
    ).first()
    if (
        quedan is None
        and deuda.fecha_acordada is None
        and deuda.nota is None
        and deuda.billetera_id is None
    ):
        db.delete(deuda)
        db.flush()


def hay_movimientos(db: Session, usuario_id: UUID, grupo_id: UUID) -> bool:
    """True si el grupo anotó algo en las deudas de esa persona."""
    return db.execute(
        select(MovimientoDeuda.id)
        .join(Deuda, MovimientoDeuda.deuda_id == Deuda.id)
        .where(Deuda.usuario_id == usuario_id, Deuda.grupo_division_id == grupo_id)
        .limit(1)
    ).first() is not None


def borrar_vacias(db: Session, usuario_id: UUID, grupo_id: UUID) -> None:
    """Borra las deudas de un grupo que quedaron sin movimientos (solo con una nota o una fecha)."""
    for deuda in db.execute(
        select(Deuda).where(Deuda.usuario_id == usuario_id, Deuda.grupo_division_id == grupo_id)
    ).scalars().all():
        if not deuda.movimientos:
            db.delete(deuda)
    db.flush()


def _nombre_libre(db: Session, deuda: Deuda) -> str:
    """El nombre de la deuda, con " 2", " 3"... si ya hay otra activa que se llama igual."""
    usadas = set(
        db.execute(
            select(Deuda.clave_persona).where(
                Deuda.usuario_id == deuda.usuario_id,
                Deuda.tipo == TipoDeuda.PERSONA,
                Deuda.estado == EstadoDeuda.ACTIVA,
                Deuda.sentido == deuda.sentido,
                Deuda.moneda == deuda.moneda,
                Deuda.id != deuda.id,
            )
        ).scalars()
    )
    nombre, numero = deuda.nombre, 1
    while clave_de_persona(nombre) in usadas:
        numero += 1
        nombre = f"{deuda.nombre} {numero}"
    return nombre


def pasar_a_comunes(
    db: Session, grupo_id: UUID, hoy: date, usuario_id: Optional[UUID] = None
) -> None:
    """
    Al borrar un grupo o al salir una persona dejando lo anotado, su deuda pasa a ser una deuda
    común con el mismo saldo. Si era algo que debo, cambia de lado y sus movimientos se dan
    vuelta. En cero queda saldada.
    """
    stmt = select(Deuda).where(Deuda.grupo_division_id == grupo_id)
    if usuario_id is not None:
        stmt = stmt.where(Deuda.usuario_id == usuario_id)
    for deuda in db.execute(stmt.order_by(Deuda.id)).scalars().all():
        saldo = CERO
        for mov in deuda.movimientos:
            capital = Decimal(str(mov.monto_capital))
            saldo += capital if mov.tipo == TipoMovimientoDeuda.ALTA else -capital
        if saldo < CERO:
            deuda.sentido = SentidoDeuda.DEBES
            for mov in deuda.movimientos:
                mov.tipo = (
                    TipoMovimientoDeuda.PAGO
                    if mov.tipo == TipoMovimientoDeuda.ALTA
                    else TipoMovimientoDeuda.ALTA
                )
        deuda.grupo_division_id = None
        if saldo == CERO:
            deuda.estado, deuda.fecha_cierre = EstadoDeuda.SALDADA, hoy
        else:
            deuda.nombre = _nombre_libre(db, deuda)
        deuda.clave_persona = clave_de_persona(deuda.nombre)
        db.flush()


def volver_de_comunes(
    db: Session,
    usuario_id: UUID,
    grupo_id: UUID,
    nombre_grupo: str,
    mov_ids: Sequence[UUID],
    hoy: date,
) -> None:
    """
    Devuelve a la deuda del grupo los movimientos que habían pasado a comunes al salir con
    'dejar'. Conserva el saldo neto total (te deben menos debés) y no mueve ninguna cuenta.
    """
    ids = list(dict.fromkeys(mov_ids))
    if not ids:
        return
    movs = list(
        db.scalars(
            select(MovimientoDeuda).where(
                MovimientoDeuda.id.in_(ids),
                MovimientoDeuda.usuario_id == usuario_id,
            )
        ).all()
    )
    if not movs:
        return

    por_deuda: dict[UUID, list[MovimientoDeuda]] = {}
    for mov in movs:
        por_deuda.setdefault(mov.deuda_id, []).append(mov)

    for deuda_id in sorted(por_deuda):
        deuda = db.get(Deuda, deuda_id)
        if deuda is None or deuda.grupo_division_id is not None:
            continue
        todos = list(
            db.scalars(
                select(MovimientoDeuda).where(MovimientoDeuda.deuda_id == deuda.id)
            ).all()
        )
        grupo_ids = {m.id for m in por_deuda[deuda_id]}
        del_grupo = [m for m in todos if m.id in grupo_ids]
        agregados = [m for m in todos if m.id not in grupo_ids]
        existente = buscar_deuda_de_grupo(db, usuario_id, grupo_id, deuda.moneda)
        era_debes = deuda.sentido == SentidoDeuda.DEBES

        if not agregados and existente is None:
            if era_debes:
                for mov in del_grupo:
                    mov.tipo = (
                        TipoMovimientoDeuda.PAGO
                        if mov.tipo == TipoMovimientoDeuda.ALTA
                        else TipoMovimientoDeuda.ALTA
                    )
            deuda.grupo_division_id = grupo_id
            deuda.sentido = SentidoDeuda.TE_DEBEN
            deuda.estado = EstadoDeuda.ACTIVA
            deuda.fecha_cierre = None
            deuda.clave_persona = None
            deuda.nombre = _nombre_deuda(nombre_grupo)
            db.flush()
            continue

        fecha_min = min(m.fecha for m in del_grupo)
        destino = deuda_de_grupo(
            db, usuario_id, grupo_id, nombre_grupo, deuda.moneda, fecha_min
        )
        for mov in del_grupo:
            if era_debes:
                mov.tipo = (
                    TipoMovimientoDeuda.PAGO
                    if mov.tipo == TipoMovimientoDeuda.ALTA
                    else TipoMovimientoDeuda.ALTA
                )
            mov.deuda_id = destino.id
            if mov.fecha < destino.fecha_inicio:
                destino.fecha_inicio = mov.fecha
        db.flush()
        db.expire(deuda, ["movimientos"])
        db.expire(destino, ["movimientos"])

        if not agregados:
            db.delete(deuda)
            db.flush()
            continue

        saldo = CERO
        for mov in agregados:
            capital = Decimal(str(mov.monto_capital))
            saldo += capital if mov.tipo == TipoMovimientoDeuda.ALTA else -capital
        if saldo < CERO:
            if any(Decimal(str(m.monto_costo or 0)) != CERO for m in agregados):
                continue
            deuda.sentido = SentidoDeuda.TE_DEBEN if era_debes else SentidoDeuda.DEBES
            for mov in agregados:
                mov.tipo = (
                    TipoMovimientoDeuda.PAGO
                    if mov.tipo == TipoMovimientoDeuda.ALTA
                    else TipoMovimientoDeuda.ALTA
                )
            deuda.estado = EstadoDeuda.ACTIVA
            deuda.fecha_cierre = None
            with db.no_autoflush:
                deuda.nombre = _nombre_libre(db, deuda)
            deuda.clave_persona = clave_de_persona(deuda.nombre)
        elif saldo == CERO:
            deuda.estado = EstadoDeuda.SALDADA
            deuda.fecha_cierre = hoy
        else:
            deuda.estado = EstadoDeuda.ACTIVA
            deuda.fecha_cierre = None
            with db.no_autoflush:
                deuda.nombre = _nombre_libre(db, deuda)
            deuda.clave_persona = clave_de_persona(deuda.nombre)
        db.flush()


def renombrar_grupo(db: Session, grupo_id: UUID, nuevo_nombre: str) -> None:
    """Actualiza el nombre de todas las deudas de ese grupo. No hace commit."""
    nombre = _nombre_deuda(nuevo_nombre)
    deudas = db.execute(
        select(Deuda).where(Deuda.grupo_division_id == grupo_id)
    ).scalars().all()
    for deuda in deudas:
        deuda.nombre = nombre
    db.flush()
