"""
Qué pasa con la división de gastos cuando alguien borra su cuenta de Argentum (7.14 D0).

- En los grupos de otros: queda su nombre (los demás necesitan las cuentas), sin vínculo con la
  cuenta borrada y sin su alias para cobrar.
- Sus grupos: pasan a la persona con cuenta que está hace más tiempo en el grupo. Si no hay
  nadie más con cuenta, el grupo se borra entero.
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Optional
from uuid import UUID

from sqlalchemy import case, delete, select, update
from sqlalchemy.orm import Session

from app.models.deuda import Deuda
from app.models.division import (
    ROL_CARGA,
    ROL_DUENO,
    AnotacionDivision,
    ClaveInvitadoDivision,
    ConsumoItemDivision,
    EventoDivision,
    GastoDivision,
    GrupoDivision,
    InvitacionDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
    PaseDivision,
    SesionInvitadoDivision,
)
from app.models.transaccion import Transaccion


def borrar_grupos(db: Session, grupos: Sequence[UUID]) -> None:
    """Borra grupos con todo lo suyo, de los hijos a los padres. No hace commit."""
    anotaciones = select(AnotacionDivision.id).where(AnotacionDivision.grupo_id.in_(grupos))
    db.execute(
        update(Transaccion)
        .where(Transaccion.anotacion_division_id.in_(anotaciones))
        .values(anotacion_division_id=None),
        execution_options={"synchronize_session": False},
    )
    db.execute(
        update(Deuda)
        .where(Deuda.grupo_division_id.in_(grupos))
        .values(grupo_division_id=None),
        execution_options={"synchronize_session": False},
    )
    gastos = select(GastoDivision.id).where(GastoDivision.grupo_id.in_(grupos))
    items = select(ItemGastoDivision.id).where(ItemGastoDivision.gasto_id.in_(gastos))
    sesiones = select(SesionInvitadoDivision.id).where(
        SesionInvitadoDivision.grupo_id.in_(grupos)
    )
    borrados = (
        (AnotacionDivision, AnotacionDivision.grupo_id.in_(grupos)),
        (ConsumoItemDivision, ConsumoItemDivision.item_id.in_(items)),
        (ItemGastoDivision, ItemGastoDivision.gasto_id.in_(gastos)),
        (ParteGastoDivision, ParteGastoDivision.gasto_id.in_(gastos)),
        (PagadorGastoDivision, PagadorGastoDivision.gasto_id.in_(gastos)),
        (PaseDivision, PaseDivision.grupo_id.in_(grupos)),
        (ClaveInvitadoDivision, ClaveInvitadoDivision.sesion_id.in_(sesiones)),
        (SesionInvitadoDivision, SesionInvitadoDivision.grupo_id.in_(grupos)),
        (InvitacionDivision, InvitacionDivision.grupo_id.in_(grupos)),
        (EventoDivision, EventoDivision.grupo_id.in_(grupos)),
        (GastoDivision, GastoDivision.grupo_id.in_(grupos)),
        (ParticipanteDivision, ParticipanteDivision.grupo_id.in_(grupos)),
        (GrupoDivision, GrupoDivision.id.in_(grupos)),
    )
    for modelo, condicion in borrados:
        db.execute(
            delete(modelo).where(condicion), execution_options={"synchronize_session": False}
        )


def _heredero(db: Session, grupo_id: UUID, usuario_id: UUID) -> Optional[ParticipanteDivision]:
    """La persona con cuenta que sigue y está hace más tiempo en el grupo."""
    return db.execute(
        select(ParticipanteDivision)
        .where(
            ParticipanteDivision.grupo_id == grupo_id,
            ParticipanteDivision.usuario_id.is_not(None),
            ParticipanteDivision.usuario_id != usuario_id,
            ParticipanteDivision.activo.is_(True),
        )
        .order_by(ParticipanteDivision.fecha_creacion, ParticipanteDivision.id)
        .limit(1)
    ).scalar_one_or_none()


def bloquear_grupos_usuario(db: Session, usuario_id: UUID) -> None:
    """Bloquea con FOR UPDATE, ordenados por id, los grupos donde participa o es dueño."""
    participa = select(ParticipanteDivision.grupo_id).where(
        ParticipanteDivision.usuario_id == usuario_id
    )
    db.scalars(
        select(GrupoDivision.id)
        .where((GrupoDivision.dueno_id == usuario_id) | (GrupoDivision.id.in_(participa)))
        .order_by(GrupoDivision.id)
        .with_for_update()
    ).all()


def desvincular_usuario(
    db: Session, usuario_id: UUID, *, solo_bloquear: bool = False
) -> None:
    """Saca a una persona de la división de gastos antes de borrar su cuenta. No hace commit."""
    bloquear_grupos_usuario(db, usuario_id)
    if solo_bloquear:
        return
    db.execute(
        update(Transaccion)
        .where(Transaccion.usuario_id == usuario_id)
        .values(anotacion_division_id=None),
        execution_options={"synchronize_session": False},
    )
    db.execute(
        delete(AnotacionDivision).where(AnotacionDivision.usuario_id == usuario_id),
        execution_options={"synchronize_session": False},
    )
    propios = db.execute(
        select(GrupoDivision).where(GrupoDivision.dueno_id == usuario_id)
    ).scalars().all()
    sin_nadie = []
    for grupo in propios:
        heredero = _heredero(db, grupo.id, usuario_id)
        if heredero is None:
            sin_nadie.append(grupo.id)
            continue
        grupo.dueno_id = heredero.usuario_id
        heredero.rol = ROL_DUENO
    db.flush()
    if sin_nadie:
        borrar_grupos(db, sin_nadie)
    db.execute(
        update(ParticipanteDivision)
        .where(ParticipanteDivision.usuario_id == usuario_id)
        .values(
            usuario_id=None,
            alias_cobro=None,
            rol=case(
                (ParticipanteDivision.rol == ROL_DUENO, ROL_CARGA),
                else_=ParticipanteDivision.rol,
            ),
        )
    )
    db.flush()
