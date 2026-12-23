"""
Borrar un grupo de división (7.14 D2).

Es un borrado lógico: nada del grupo se borra de la base y desde ahí toda ruta da el mismo 404
(acceso.py). Se puede con saldos sin saldar (P1). Si hay algo anotado en mis cuentas, quien borra
elige: dejarlo como está o sacarlo todo. Lo de otras personas con cuenta siempre queda.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.division import GRUPO_BORRADO, GrupoDivision, ParticipanteDivision
from app.services.division import errores
from app.services.division.anotar_borrado import (
    dejar_lo_anotado,
    sacar_lo_anotado,
    tiene_anotado,
)
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.utils.fecha import hoy_argentina

DEJAR = "dejar"
SACAR = "sacar"


def borrar_grupo(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, version: int,
    anotado: Optional[str] = None,
) -> None:
    """Borra el grupo dejando o sacando lo que ya está en mis cuentas."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    hay = tiene_anotado(db, grupo.id, yo.usuario_id)
    if hay and anotado not in (DEJAR, SACAR):
        raise ErrorDivision(errores.ANOTADO_FALTA, 409)
    if anotado == SACAR or not hay:
        sacar_lo_anotado(db, grupo.id, yo.usuario_id)
    dejar_lo_anotado(db, grupo.id, hoy_argentina())
    grupo.estado = GRUPO_BORRADO
    grupo.fecha_borrado = datetime.now(timezone.utc)
    grupo.version += 1
    db.flush()
    antes = {"nombre": grupo.nombre, "moneda": grupo.moneda.value}
    anotar(db, grupo, yo, "grupo_borrado", "grupo", grupo.id, antes=antes)
