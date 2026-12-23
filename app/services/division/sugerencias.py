"""
De quién puede ser una plata que entró o salió, según los grupos (7.14 D2). Solo lee.

Mira los pases que faltan en mis grupos activos y propone los que coinciden en el monto o en el
nombre. Nunca anota nada: se confirma cargando el pase con esa transacción. La cantidad de
consultas no depende de cuántos grupos haya.
"""
from __future__ import annotations

import re
from datetime import timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.division import (
    ANOTAR_NUNCA,
    GRUPO_ACTIVO,
    EventoDivision,
    GrupoDivision,
    ParticipanteDivision,
)
from app.models.transaccion import TipoTransaccion, Transaccion
from app.services.division import errores
from app.services.division.anotar_pases import sirve_para_pase
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.liquidacion import liquidar_grupos
from app.services.division.textos import texto_sugerencia
from app.utils.nombres import clave_de_persona

MAXIMO_SUGERENCIAS = 5


def _nombra(descripcion: str, persona: str) -> bool:
    """True si el nombre está entero en la descripción, sin mirar tildes ni mayúsculas."""
    texto = " ".join(clave_de_persona(palabra) for palabra in (descripcion or "").split())
    clave = clave_de_persona(persona)
    return bool(clave) and re.search(rf"(?<!\w){re.escape(clave)}(?!\w)", texto) is not None


def sugerencias_de_cobro(
    db: Session, usuario_id: UUID, transaccion_id: UUID
) -> list[dict[str, Any]]:
    """Hasta cinco pases pendientes que pueden ser esa plata, el más probable primero."""
    tx = db.execute(
        select(Transaccion).where(
            Transaccion.id == transaccion_id, Transaccion.usuario_id == usuario_id
        )
    ).scalar_one_or_none()
    if tx is None:
        raise ErrorDivision(errores.PAGO_NO_EXISTE, 404)
    entra = tx.tipo == TipoTransaccion.INGRESO
    if not sirve_para_pase(db, tx, sale=not entra):
        return []

    grupos = {
        g.id: g
        for g in db.scalars(
            select(GrupoDivision)
            .join(ParticipanteDivision, ParticipanteDivision.grupo_id == GrupoDivision.id)
            .where(
                ParticipanteDivision.usuario_id == usuario_id,
                ParticipanteDivision.activo.is_(True),
                ParticipanteDivision.anotar != ANOTAR_NUNCA,
                GrupoDivision.estado == GRUPO_ACTIVO,
            )
        ).all()
    }
    if not grupos:
        return []
    personas: dict[UUID, ParticipanteDivision] = {}
    orden: dict[UUID, list[UUID]] = {gid: [] for gid in grupos}
    for p in db.scalars(
        select(ParticipanteDivision)
        .where(ParticipanteDivision.grupo_id.in_(grupos))
        .order_by(ParticipanteDivision.fecha_creacion, ParticipanteDivision.id)
    ).all():
        personas[p.id] = p
        orden[p.grupo_id].append(p.id)
    grupos_ok = list(grupos)
    ultimos = dict(
        db.execute(
            select(EventoDivision.grupo_id, func.max(EventoDivision.fecha_creacion))
            .where(EventoDivision.grupo_id.in_(grupos_ok))
            .group_by(EventoDivision.grupo_id)
        ).all()
    )

    monto = Decimal(str(tx.monto)).quantize(CENTAVO)
    halladas: list[tuple[tuple, dict[str, Any]]] = []
    for gid, monedas in liquidar_grupos(db, grupos_ok, personas_por_grupo=orden).items():
        ultimo = ultimos.get(gid) or grupos[gid].fecha_creacion
        if ultimo.tzinfo is None:
            ultimo = ultimo.replace(tzinfo=timezone.utc)
        for pase in (ps for m in monedas if m.moneda == tx.moneda for ps in m.pases):
            mio, otro_id = (pase.a, pase.de) if entra else (pase.de, pase.a)
            if personas[mio].usuario_id != usuario_id:
                continue
            otro = personas[otro_id]
            pendiente = Decimal(pase.monto).quantize(CENTAVO)
            monto_igual = pendiente == monto
            nombrada = _nombra(tx.descripcion, otro.nombre)
            if not (monto_igual or nombrada):
                continue
            puesto = 0 if monto_igual and nombrada else 1 if monto_igual else 2
            clave = (puesto, -ultimo.timestamp(), orden[gid].index(otro_id))
            halladas.append((clave, {
                "grupo_id": gid, "grupo": grupos[gid].nombre,
                "persona_id": otro.id, "persona": otro.nombre,
                "de_id": pase.de, "a_id": pase.a, "pendiente": pendiente,
                "monto_igual": monto_igual,
                "texto": texto_sugerencia(entra, otro.nombre, grupos[gid].nombre),
            }))
    halladas.sort(key=lambda par: par[0])
    return [datos for _, datos in halladas[:MAXIMO_SUGERENCIAS]]
