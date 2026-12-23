"""
Altas mínimas para los tests de división de gastos (7.14): un grupo con sus personas y un gasto
con todo lo que cuelga de él, armados a mano sobre la sesión SQLite.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.division import (
    ROL_CARGA,
    ROL_DUENO,
    AnotacionDivision,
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
)
from app.models.usuario import Moneda
from app.utils.nombres import clave_de_persona

TABLAS = (
    GrupoDivision, ParticipanteDivision, GastoDivision, PagadorGastoDivision, ItemGastoDivision,
    ConsumoItemDivision, ParteGastoDivision, PaseDivision, InvitacionDivision, EventoDivision,
    AnotacionDivision,
)


def crear_grupo(db: Session, dueno_id: UUID, nombre: str = "Viaje") -> GrupoDivision:
    """Un grupo en pesos (el dueño se suma aparte con crear_participante)."""
    grupo = GrupoDivision(dueno_id=dueno_id, nombre=nombre, moneda=Moneda.ARS)
    db.add(grupo)
    db.flush()
    return grupo


def crear_participante(
    db: Session, grupo: GrupoDivision, nombre: str, usuario_id: Optional[UUID] = None,
    dia: int = 1, **datos,
) -> ParticipanteDivision:
    """Una persona del grupo; dia ordena quién está hace más tiempo."""
    persona = ParticipanteDivision(
        grupo_id=grupo.id, usuario_id=usuario_id, nombre=nombre,
        clave_persona=clave_de_persona(nombre),
        rol=ROL_DUENO if usuario_id == grupo.dueno_id else ROL_CARGA,
        fecha_creacion=datetime(2026, 12, dia, 12, tzinfo=timezone.utc), **datos,
    )
    db.add(persona)
    db.flush()
    return persona


def crear_gasto_completo(
    db: Session, grupo: GrupoDivision, pone: ParticipanteDivision, otro: ParticipanteDivision
) -> GastoDivision:
    """Una fila en cada tabla que cuelga de un grupo: gasto con todo, pase, link y evento."""
    gasto = GastoDivision(
        grupo_id=grupo.id, descripcion="Cena", fecha=date(2026, 12, 20), moneda=Moneda.ARS,
        total=Decimal("1000"), modo="items", cargado_por_id=pone.id,
    )
    db.add(gasto)
    db.flush()
    item = ItemGastoDivision(
        gasto_id=gasto.id, tipo="consumo", monto=Decimal("1000"), forma="consumo"
    )
    db.add(item)
    db.flush()
    db.add_all([
        PagadorGastoDivision(gasto_id=gasto.id, participante_id=pone.id, monto=Decimal("1000")),
        ConsumoItemDivision(item_id=item.id, participante_id=otro.id),
        ParteGastoDivision(gasto_id=gasto.id, participante_id=pone.id, monto=Decimal("500")),
        ParteGastoDivision(gasto_id=gasto.id, participante_id=otro.id, monto=Decimal("500")),
        PaseDivision(
            grupo_id=grupo.id, de_id=otro.id, a_id=pone.id, monto=Decimal("500"),
            moneda=Moneda.ARS, fecha=date(2026, 12, 21), cargado_por_id=otro.id,
        ),
        InvitacionDivision(
            grupo_id=grupo.id, token_hmac=grupo.id.hex * 2, rol=ROL_CARGA,
            vence_en=datetime(2027, 1, 20, tzinfo=timezone.utc), creada_por_id=pone.id,
        ),
        EventoDivision(
            grupo_id=grupo.id, participante_id=pone.id, tipo="gasto_cargado", entidad="gasto",
            entidad_id=gasto.id,
        ),
    ])
    db.flush()
    return gasto


def filas_por_tabla(db: Session) -> dict[str, int]:
    """Cuántas filas tiene cada tabla de la división."""
    return {
        t.__tablename__: db.scalar(select(func.count()).select_from(t)) for t in TABLAS
    }
