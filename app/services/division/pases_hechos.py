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
    PASE_RECHAZADO,
    ROL_DUENO,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.models.usuario import Moneda
from app.services.division import errores
from app.services.division.acceso import (
    controlar_en_nombre_de,
    pase_del_grupo,
    persona_del_grupo,
    puede_confirmar,
)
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
    estado = (
        PASE_CONFIRMADO if (a.id == quien.id or not puede_confirmar(db, a)) else PASE_AVISADO
    )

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
    de = persona_del_grupo(db, grupo.id, pase.de_id)
    a = persona_del_grupo(db, grupo.id, pase.a_id)
    if pase.tipo == PASE_PERDON:
        controlar_en_nombre_de(db, quien, a)
    if pase.borrado_en is not None:
        return pase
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
    """Restaura un pase eliminado con el estado que corresponde a quien restaura."""
    pase = pase_del_grupo(db, grupo.id, pase_id)
    de = persona_del_grupo(db, grupo.id, pase.de_id)
    a = persona_del_grupo(db, grupo.id, pase.a_id)
    if pase.tipo == PASE_PERDON:
        controlar_en_nombre_de(db, quien, a)
    if pase.borrado_en is None:
        return pase
    pase.borrado_en = None
    pase.borrado_por_id = None
    if pase.tipo != PASE_PERDON:
        pase.estado = (
            PASE_CONFIRMADO if (a.id == quien.id or not puede_confirmar(db, a)) else PASE_AVISADO
        )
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


def _pase_para_confirmar(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision, pase_id: UUID
) -> tuple[PaseDivision, ParticipanteDivision, ParticipanteDivision]:
    pase = pase_del_grupo(db, grupo.id, pase_id)
    if pase.borrado_en is not None:
        raise ErrorDivision(errores.NO_EXISTE_PASE, 404)
    if pase.tipo == PASE_PERDON:
        raise ErrorDivision(errores.ES_PERDON, 400)
    de = persona_del_grupo(db, grupo.id, pase.de_id)
    a = persona_del_grupo(db, grupo.id, pase.a_id)
    puede = quien.id == a.id or (quien.rol == ROL_DUENO and not puede_confirmar(db, a))
    if not puede:
        raise ErrorDivision(errores.PASE_LO_CONFIRMA, 403)
    return pase, de, a


def confirmar_pase(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    pase_id: UUID,
) -> tuple[PaseDivision, str]:
    """Confirma un pase avisado o rechazado; devuelve (pase, estado_antes)."""
    pase, de, a = _pase_para_confirmar(db, grupo, quien, pase_id)
    estado_antes = pase.estado
    if estado_antes != PASE_CONFIRMADO:
        pase.estado = PASE_CONFIRMADO
        db.flush()
        anotar(
            db,
            grupo,
            quien,
            "pase_confirmado",
            "pase",
            pase.id,
            despues=foto_pase(pase, de.nombre, a.nombre),
        )
    return pase, estado_antes


def rechazar_pase(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    pase_id: UUID,
) -> tuple[PaseDivision, bool]:
    """Rechaza un pase (sale de saldos y cuentas); si ya estaba rechazado, no hace nada."""
    pase, de, a = _pase_para_confirmar(db, grupo, quien, pase_id)
    if pase.estado == PASE_RECHAZADO:
        return pase, False
    pase.estado = PASE_RECHAZADO
    db.flush()
    anotar(
        db,
        grupo,
        quien,
        "pase_rechazado",
        "pase",
        pase.id,
        despues=foto_pase(pase, de.nombre, a.nombre),
    )
    return pase, True
