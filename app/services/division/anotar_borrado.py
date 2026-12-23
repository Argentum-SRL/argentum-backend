"""
Qué pasa con lo anotado en las cuentas de cada persona al borrar un grupo (7.14 D2).

- Sacar: se deshace gasto por gasto y pase por pase, y se borran la deuda y las anotaciones.
- Dejar: los números no cambian. La deuda del grupo pasa a ser una deuda común (con su lado) y
  las marcas quedan, para que las filas de relleno sigan sin verse.
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.division import AnotacionDivision
from app.models.transaccion import Transaccion
from app.services.deudas import deudas_de_grupo
from app.services.division import anotar_gastos, anotar_pases


def tiene_anotado(db: Session, grupo_id: UUID, usuario_id: UUID) -> bool:
    """True si el grupo tiene algo activo (no congelado) en las cuentas o deudas de esa persona."""
    con_filas = db.execute(
        select(Transaccion.id)
        .join(AnotacionDivision, Transaccion.anotacion_division_id == AnotacionDivision.id)
        .where(
            AnotacionDivision.grupo_id == grupo_id,
            AnotacionDivision.usuario_id == usuario_id,
            AnotacionDivision.congelada.is_(False),
        )
        .limit(1)
    ).first()
    return con_filas is not None or deudas_de_grupo.hay_movimientos(db, usuario_id, grupo_id)


def sacar_lo_anotado(
    db: Session, grupo_id: UUID, usuario_id: UUID, *, conservar_anotaciones: bool = False
) -> None:
    """Deshace todo lo no congelado que el grupo anotó en las cuentas de esa persona."""
    for anot in db.scalars(
        select(AnotacionDivision)
        .where(
            AnotacionDivision.grupo_id == grupo_id,
            AnotacionDivision.usuario_id == usuario_id,
            AnotacionDivision.congelada.is_(False),
        )
        # De mayor medio a 0: el movimiento de la deuda está en el 0.
        .order_by(
            AnotacionDivision.medio.desc(), AnotacionDivision.fecha_creacion, AnotacionDivision.id
        )
    ).all():
        modulo = anotar_gastos if anot.gasto_id is not None else anotar_pases
        modulo.quitar_anotacion(db, anot, borrar=not conservar_anotaciones)
    deudas_de_grupo.borrar_vacias(db, usuario_id, grupo_id)


def congelar_lo_anotado(db: Session, grupo_id: UUID, usuario_id: UUID, hoy: date) -> None:
    """Pasa la deuda de esa persona a común y congela todas sus anotaciones del grupo."""
    deudas_de_grupo.pasar_a_comunes(db, grupo_id, hoy, usuario_id=usuario_id)
    db.execute(
        update(AnotacionDivision)
        .where(
            AnotacionDivision.grupo_id == grupo_id,
            AnotacionDivision.usuario_id == usuario_id,
            AnotacionDivision.congelada.is_(False),
        )
        .values(congelada=True),
        execution_options={"synchronize_session": False},
    )
    db.flush()


def dejar_lo_anotado(db: Session, grupo_id: UUID, hoy: date) -> None:
    """Las deudas que le quedan al grupo pasan a ser deudas comunes de cada persona."""
    deudas_de_grupo.pasar_a_comunes(db, grupo_id, hoy)
