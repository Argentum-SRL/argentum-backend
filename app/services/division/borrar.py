"""
Borrar un grupo de división (7.14 D2).

Es un borrado lógico: nada del grupo se borra de la base y desde ahí toda ruta da el mismo 404
(acceso.py). Se puede con saldos sin saldar (P1). Lo anotado en las cuentas de cada persona queda
siempre, también lo de quien borra (decisión del 23/12): lo que no se quiera se elimina después
desde los movimientos o desde Deudas. Lo que estaba en duda o sin aprobar se guarda como está
cargado en ese momento.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import (
    GASTO_FIRME, GRUPO_BORRADO, GastoDivision, GrupoDivision, ParticipanteDivision,
)
from app.services.division import errores
from app.services.division.anotar_borrado import dejar_lo_anotado
from app.services.division.anotar_gastos import sincronizar_gasto
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.utils.fecha import hoy_argentina


def _guardar_lo_sin_resolver(db: Session, grupo: GrupoDivision) -> list[str]:
    """
    Anota en las cuentas de cada persona los gastos en duda o sin aprobar, como están cargados.
    Definido el 23/12 a partir de "todos los movimientos deberían quedar guardados".
    """
    gastos = db.scalars(
        select(GastoDivision)
        .where(
            GastoDivision.grupo_id == grupo.id,
            GastoDivision.borrado_en.is_(None),
            GastoDivision.estado != GASTO_FIRME,
        )
        .order_by(GastoDivision.fecha, GastoDivision.fecha_creacion, GastoDivision.id)
    ).all()
    for gasto in gastos:
        gasto.estado, gasto.falta_aprobar = GASTO_FIRME, False
        gasto.duda_por_id = gasto.duda_motivo = None
        db.flush()
        sincronizar_gasto(db, grupo, gasto, usuario_pago_id=None, al_restaurar=True)
    return [str(gasto.id) for gasto in gastos]


def borrar_grupo(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, version: int
) -> None:
    """Borra el grupo. Lo que ya está en las cuentas de cada persona queda igual."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    sin_resolver = _guardar_lo_sin_resolver(db, grupo)
    dejar_lo_anotado(db, grupo.id, hoy_argentina())
    grupo.estado = GRUPO_BORRADO
    grupo.fecha_borrado = datetime.now(timezone.utc)
    grupo.version += 1
    db.flush()
    antes = {"nombre": grupo.nombre, "moneda": grupo.moneda.value}
    if sin_resolver:
        antes["gastos_sin_resolver"] = sin_resolver
    anotar(db, grupo, yo, "grupo_borrado", "grupo", grupo.id, antes=antes)
