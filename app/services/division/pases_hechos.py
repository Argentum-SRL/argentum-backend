"""
Pases hechos entre personas del grupo (7.14 D1): la plata que ya se pasaron para saldar.

Nunca frena por el monto (puede ser más que lo que falta, P1) y permite personas inactivas
(quien se fue puede saldar). En D1 quien carga es el dueño y los demás no tienen cuenta, así que
todo pase queda confirmado. Nunca se borra la fila: se elimina y se puede restaurar.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.division import (
    PASE_AVISADO,
    PASE_CONFIRMADO,
    PASE_PERDON,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.models.usuario import Moneda
from app.services.division import errores
from app.services.division.acceso import pase_del_grupo, persona_del_grupo
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.utils.fecha import hoy_argentina


def foto_pase(pase: PaseDivision, nombre_de: str, nombre_a: str) -> dict[str, Any]:
    return {
        "de": {"id": str(pase.de_id), "nombre": nombre_de},
        "a": {"id": str(pase.a_id), "nombre": nombre_a},
        "monto": str(Decimal(pase.monto).quantize(CENTAVO)),
        "moneda": pase.moneda.value,
        "fecha": pase.fecha.isoformat(),
    }


def crear_pase(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    de_id: UUID,
    a_id: UUID,
    monto: Decimal,
    moneda: Optional[Moneda] = None,
    fecha: Optional[date] = None,
) -> PaseDivision:
    """Registra un pase de plata entre dos personas del grupo y anota el evento pase_cargado."""
    de = persona_del_grupo(db, grupo.id, de_id)
    a = persona_del_grupo(db, grupo.id, a_id)
    if de.id == a.id:
        raise ErrorDivision(errores.PASE_MISMA_PERSONA)

    hoy = hoy_argentina()
    fecha_pase = fecha if fecha is not None else hoy
    if fecha_pase > hoy:
        raise ErrorDivision(errores.FECHA_FUTURA)

    moneda_pase = moneda if moneda is not None else grupo.moneda
    estado = PASE_CONFIRMADO if (a.id == quien.id or a.usuario_id is None) else PASE_AVISADO

    pase = PaseDivision(
        grupo_id=grupo.id,
        de_id=de.id,
        a_id=a.id,
        monto=Decimal(monto).quantize(CENTAVO),
        moneda=moneda_pase,
        fecha=fecha_pase,
        estado=estado,
        cargado_por_id=quien.id,
    )
    db.add(pase)
    db.flush()
    anotar(
        db,
        grupo,
        quien,
        "pase_cargado",
        "pase",
        pase.id,
        despues=foto_pase(pase, de.nombre, a.nombre),
    )
    return pase


def eliminar_pase(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    pase_id: UUID,
) -> PaseDivision:
    """Marca un pase como eliminado. Si ya estaba eliminado, no hace nada."""
    pase = pase_del_grupo(db, grupo.id, pase_id)
    if pase.borrado_en is not None:
        return pase
    de = persona_del_grupo(db, grupo.id, pase.de_id)
    a = persona_del_grupo(db, grupo.id, pase.a_id)
    pase.borrado_en = datetime.now(timezone.utc)
    pase.borrado_por_id = quien.id
    db.flush()
    tipo_ev = "perdon_eliminado" if pase.tipo == PASE_PERDON else "pase_eliminado"
    anotar(
        db,
        grupo,
        quien,
        tipo_ev,
        "pase",
        pase.id,
        antes=foto_pase(pase, de.nombre, a.nombre),
    )
    return pase


def restaurar_pase(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    pase_id: UUID,
) -> PaseDivision:
    """Restaura un pase eliminado. Si ya estaba activo, no hace nada."""
    pase = pase_del_grupo(db, grupo.id, pase_id)
    if pase.borrado_en is None:
        return pase
    de = persona_del_grupo(db, grupo.id, pase.de_id)
    a = persona_del_grupo(db, grupo.id, pase.a_id)
    pase.borrado_en = None
    pase.borrado_por_id = None
    db.flush()
    tipo_ev = "perdon_restaurado" if pase.tipo == PASE_PERDON else "pase_restaurado"
    anotar(
        db,
        grupo,
        quien,
        tipo_ev,
        "pase",
        pase.id,
        despues=foto_pase(pase, de.nombre, a.nombre),
    )
    return pase
