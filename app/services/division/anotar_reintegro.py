"""
El reintegro del banco en la compra de una persona por un gasto del grupo (7.14 D2).

El reintegro vive en la compra, como cualquier otro (reintegro_service). Si está repartido en el
grupo, la compra de quien lo recibió tiene siempre ese mismo monto y esa fecha. Al eliminar el
gasto, el reintegro de una compra creada por el grupo se guarda en datos_pago para rehacerlo si
se restaura; el de una compra que ya existía queda en esa compra: esa plata entró igual.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import AnotacionDivision, EventoDivision, GastoDivision
from app.models.transaccion import Transaccion
from app.services import reintegro_service
from app.services.definiciones_service import cond_parte_de, cond_reintegro_de
from app.services.division import errores
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision


def disponible_de(db: Session, compra: Transaccion) -> Decimal:
    """Lo que queda de una compra sin lo que ya devolvieron otros por fuera del grupo."""
    partes = db.scalars(
        select(Transaccion.monto).where(
            cond_parte_de(compra.id), Transaccion.anotacion_division_id.is_(None)
        )
    ).all()
    return Decimal(str(compra.monto)).quantize(CENTAVO) - sum(
        (abs(Decimal(str(m))) for m in partes), CERO
    )


def reintegro_de_compra(db: Session, compra: Transaccion) -> Optional[dict[str, Any]]:
    """El reintegro cargado en la compra (monto, recibido y fecha), o None."""
    filas = db.execute(
        select(Transaccion.monto, Transaccion.fecha).where(cond_reintegro_de(compra.id))
    ).all()
    if compra.reintegro_esperado is None and not filas:
        return None
    monto = compra.reintegro_esperado
    if monto is None:
        monto = abs(Decimal(str(filas[0].monto)))
    return {
        "monto": str(Decimal(str(monto)).quantize(CENTAVO)),
        "recibido": bool(filas),
        # Con tarjeta hay dos filas: la del día que llegó y la del resumen, que es posterior.
        "fecha": min(f.fecha for f in filas).isoformat() if filas else None,
    }


def poner_reintegro(db: Session, compra: Transaccion, datos: dict[str, Any]) -> None:
    """Deja el reintegro de la compra igual a `datos`; frena si con las partes no alcanza."""
    if reintegro_de_compra(db, compra) == datos:
        return
    monto = Decimal(datos["monto"])
    if monto > disponible_de(db, compra):
        raise ErrorDivision(errores.REINTEGRO_YA_USADO)
    db.expire(compra, ["espejos_reintegro"])
    reintegro_service.registrar_o_actualizar_reintegro(
        db, compra.usuario_id, compra.id, monto, recibido=datos["recibido"],
        fecha_recibido=date.fromisoformat(datos["fecha"]) if datos["fecha"] else None,
        commit=False, desde_grupo=True,
    )
    db.expire(compra, ["espejos_reintegro"])


def sacar_reintegro(db: Session, compra: Transaccion) -> bool:
    """Saca el reintegro de la compra. False si no tenía."""
    if reintegro_de_compra(db, compra) is None:
        return False
    reintegro_service.eliminar_reintegro(
        db, compra.usuario_id, compra.id, commit=False, desde_grupo=True
    )
    db.expire(compra, ["espejos_reintegro"])
    return True


def _fecha_del_reparto(db: Session, gasto: GastoDivision) -> str:
    """La fecha del reintegro repartido, que queda en el historial del grupo."""
    foto = db.scalars(
        select(EventoDivision.despues)
        .where(
            EventoDivision.grupo_id == gasto.grupo_id,
            EventoDivision.entidad_id == gasto.id,
            EventoDivision.tipo == "reintegro_repartido",
        )
        .order_by(EventoDivision.fecha_creacion.desc())
        .limit(1)
    ).first()
    return foto["fecha"] if foto else gasto.fecha.isoformat()


def es_repartido_de(gasto: GastoDivision, participante_id: UUID) -> bool:
    """True si el gasto tiene un reintegro repartido y lo recibió esa persona."""
    return gasto.reintegro_monto is not None and gasto.reintegro_participante_id == participante_id


def reintegro_que_va(
    db: Session, gasto: GastoDivision, participante_id: UUID, guardado: Optional[dict[str, Any]]
) -> Optional[dict[str, Any]]:
    """El reintegro que tiene que tener la compra: el repartido o el que tenía al eliminarse."""
    if es_repartido_de(gasto, participante_id):
        return {
            "monto": str(Decimal(str(gasto.reintegro_monto)).quantize(CENTAVO)),
            "recibido": True,
            "fecha": _fecha_del_reparto(db, gasto),
        }
    return guardado


def compra_anotada(db: Session, gasto_id: UUID, participante_id: UUID) -> Optional[Transaccion]:
    """La compra con la que esa persona pagó el gasto, si la tiene anotada."""
    compra_id = db.scalar(
        select(AnotacionDivision.transaccion_id).where(
            AnotacionDivision.gasto_id == gasto_id,
            AnotacionDivision.participante_id == participante_id,
        )
    )
    return db.get(Transaccion, compra_id) if compra_id is not None else None
