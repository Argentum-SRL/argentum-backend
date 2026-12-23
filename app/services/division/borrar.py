"""
Borrar un grupo de división (7.14 D2).

Es un borrado lógico: nada del grupo se borra de la base y desde ahí toda ruta da el mismo 404
(acceso.py). Se puede con saldos sin saldar (P1). Lo anotado en las cuentas de cada persona queda
siempre, también lo de quien borra (decisión del 23/12): lo que no se quiera se elimina después
desde los movimientos o desde Deudas.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.division import GRUPO_BORRADO, GrupoDivision, ParticipanteDivision
from app.services.division import errores
from app.services.division.anotar_borrado import dejar_lo_anotado
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.utils.fecha import hoy_argentina


def borrar_grupo(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, version: int
) -> None:
    """Borra el grupo. Lo que ya está en las cuentas de cada persona queda igual."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    dejar_lo_anotado(db, grupo.id, hoy_argentina())
    grupo.estado = GRUPO_BORRADO
    grupo.fecha_borrado = datetime.now(timezone.utc)
    grupo.version += 1
    db.flush()
    antes = {"nombre": grupo.nombre, "moneda": grupo.moneda.value}
    anotar(db, grupo, yo, "grupo_borrado", "grupo", grupo.id, antes=antes)
