"""
Perdonar una deuda dentro de un grupo de división, toda o una parte (7.14 D2, E1).

Un perdón se guarda como un PaseDivision con tipo 'perdon' (de = quien debía, a = quien perdona)
y estado siempre confirmado. Así el motor de saldos (liquidacion.py) lo descuenta sin cambios.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.division import (
    PASE_CONFIRMADO,
    PASE_PERDON,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.models.usuario import Moneda
from app.services.division import errores
from app.services.division.acceso import controlar_en_nombre_de, persona_del_grupo
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.services.division.liquidacion import saldos_de_grupos
from app.services.division.pases_hechos import foto_pase
from app.utils.fecha import hoy_argentina


def crear_perdon(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    de_id: UUID,
    a_id: UUID,
    monto: Optional[Decimal] = None,
    moneda: Optional[Moneda] = None,
    fecha: Optional[date] = None,
) -> PaseDivision:
    """Perdona toda o parte de la deuda entre dos personas del grupo y anota perdon_cargado."""
    de = persona_del_grupo(db, grupo.id, de_id)
    a = persona_del_grupo(db, grupo.id, a_id)
    controlar_en_nombre_de(db, quien, a)
    if de.id == a.id:
        raise ErrorDivision(errores.PASE_MISMA_PERSONA)

    hoy = hoy_argentina()
    fecha_perdon = fecha if fecha is not None else hoy
    if fecha_perdon > hoy:
        raise ErrorDivision(errores.FECHA_FUTURA)

    moneda_perdon = moneda if moneda is not None else grupo.moneda
    saldos_mon = saldos_de_grupos(db, [grupo.id]).get(grupo.id, {}).get(moneda_perdon, {})
    debe_de = -Decimal(saldos_mon.get(de.id, CERO))
    recibe_a = Decimal(saldos_mon.get(a.id, CERO))
    tope = min(debe_de, recibe_a).quantize(CENTAVO)
    if tope <= CERO:
        raise ErrorDivision(errores.SIN_DEUDA)

    monto_final = tope if monto is None else Decimal(monto).quantize(CENTAVO)
    if monto_final <= CERO:
        raise ErrorDivision(errores.MONTO_NEGATIVO)
    if monto_final > tope:
        raise ErrorDivision(errores.PERDON_GRANDE)

    pase = PaseDivision(
        grupo_id=grupo.id,
        de_id=de.id,
        a_id=a.id,
        monto=monto_final,
        moneda=moneda_perdon,
        fecha=fecha_perdon,
        estado=PASE_CONFIRMADO,
        tipo=PASE_PERDON,
        cargado_por_id=quien.id,
    )
    db.add(pase)
    db.flush()
    anotar(
        db,
        grupo,
        quien,
        "perdon_cargado",
        "pase",
        pase.id,
        despues=foto_pase(pase, de.nombre, a.nombre),
    )
    return pase
