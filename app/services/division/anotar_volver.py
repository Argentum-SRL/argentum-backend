"""
Descongelado al volver a un grupo después de salir con 'dejar', ser sacado o liberado (7.14 D3 p4).

Devuelve las deudas comunes que correspondían a anotaciones congeladas de esa misma persona y
cuenta a la deuda del grupo, quita la marca congelada y decide qué gastos y pases no cambiaron
desde la salida para no rehacerlos innecesariamente.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.deuda import Deuda, MovimientoDeuda, TipoMovimientoDeuda
from app.models.division import (
    GASTO_FIRME,
    PASE_RECHAZADO,
    AnotacionDivision,
    EventoDivision,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.services.deudas import deudas_de_grupo
from app.services.division import anotar_cuentas as ac, anotar_medios as am
from app.services.division.anotar_gastos import _montos_participante
from app.services.division.calculo import CENTAVO, CERO
from app.utils.fecha import hoy_argentina


def descongelar_al_volver(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision
) -> tuple[dict[UUID, Optional[datetime]], dict[UUID, Optional[datetime]]]:
    """
    Descongela las anotaciones de ESE participante y ESE usuario en el grupo, devuelve sus
    movimientos a la deuda del grupo y devuelve los gastos y los pases descongelados, cada uno
    con la fecha del último evento del grupo cuando se congeló (None si no se sabe).
    """
    if yo.usuario_id is None:
        return {}, {}

    congeladas = list(
        db.scalars(
            select(AnotacionDivision).where(
                AnotacionDivision.grupo_id == grupo.id,
                AnotacionDivision.participante_id == yo.id,
                AnotacionDivision.usuario_id == yo.usuario_id,
                AnotacionDivision.congelada.is_(True),
            )
        ).all()
    )
    if not congeladas:
        return {}, {}

    mov_ids = [a.movimiento_deuda_id for a in congeladas if a.movimiento_deuda_id is not None]
    if mov_ids:
        deudas_de_grupo.volver_de_comunes(
            db, yo.usuario_id, grupo.id, grupo.nombre, mov_ids, hoy_argentina()
        )

    gastos_desc: dict[UUID, Optional[datetime]] = {}
    pases_desc: dict[UUID, Optional[datetime]] = {}
    for anot in congeladas:
        anot.congelada = False
        datos = dict(anot.datos_pago or {})
        texto = datos.pop("congelada_hasta", None)
        anot.datos_pago = datos or None
        hasta = datetime.fromisoformat(texto) if texto else None
        if anot.gasto_id is not None:
            gastos_desc[anot.gasto_id] = hasta
        elif anot.pase_id is not None:
            pases_desc[anot.pase_id] = hasta
    db.flush()
    return gastos_desc, pases_desc


def _tuvo_eventos_desde(
    db: Session,
    grupo_id: UUID,
    entidad: str,
    entidad_id: UUID,
    hasta: Optional[datetime],
) -> bool:
    if hasta is None:
        return True
    return (
        db.scalar(
            select(EventoDivision.id)
            .where(
                EventoDivision.grupo_id == grupo_id,
                EventoDivision.entidad == entidad,
                EventoDivision.entidad_id == entidad_id,
                EventoDivision.fecha_creacion > hasta,
            )
            .limit(1)
        )
        is not None
    )


def _movimiento_coincide(
    db: Session,
    mov_id: Optional[UUID],
    grupo_id: UUID,
    usuario_id: UUID,
    delta: Decimal,
    moneda: Moneda,
) -> bool:
    """True si el movimiento en la deuda del grupo coincide en signo, monto y moneda."""
    delta_q = delta.quantize(CENTAVO)
    if delta_q == CERO:
        return mov_id is None or db.get(MovimientoDeuda, mov_id) is None
    if mov_id is None:
        return False
    mov = db.get(MovimientoDeuda, mov_id)
    if mov is None:
        return False
    deuda = db.get(Deuda, mov.deuda_id)
    if (
        deuda is None
        or deuda.grupo_division_id != grupo_id
        or deuda.usuario_id != usuario_id
        or deuda.moneda != moneda
    ):
        return False
    tipo_esperado = TipoMovimientoDeuda.ALTA if delta_q > CERO else TipoMovimientoDeuda.PAGO
    return (
        mov.tipo == tipo_esperado
        and Decimal(str(mov.monto_capital)).quantize(CENTAVO) == abs(delta_q)
    )


def gasto_sin_cambios_al_volver(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto: GastoDivision,
    hasta: Optional[datetime],
) -> bool:
    """
    True si el gasto descongelado no cambió desde que se congeló y su movimiento de deuda coincide hoy.
    En ese caso solo actualiza la descripción de la compra creada por si cambió el nombre del grupo.
    """
    if gasto.borrado_en is not None or gasto.estado != GASTO_FIRME or yo.usuario_id is None:
        return False
    if _tuvo_eventos_desde(db, grupo.id, "gasto", gasto.id, hasta):
        return False
    anots = am.buscar_anotaciones(db, gasto.id, yo.id, yo.usuario_id)
    anot0 = next((a for a in anots if a.medio == 0), None)
    if anot0 is None:
        return False
    _p, _q, delta = _montos_participante(db, gasto, yo.id)
    if not _movimiento_coincide(
        db, anot0.movimiento_deuda_id, grupo.id, yo.usuario_id, delta, gasto.moneda
    ):
        return False
    desc_compra = f"{gasto.descripcion} ({grupo.nombre})"
    for anot in anots:
        if anot.transaccion_creada and anot.transaccion_id is not None:
            compra = db.get(Transaccion, anot.transaccion_id)
            if compra is not None:
                ac.actualizar_descripcion_compra(db, compra, desc_compra)
    return True


def pase_sin_cambios_al_volver(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    pase: PaseDivision,
    hasta: Optional[datetime],
) -> bool:
    """True si el pase descongelado no cambió desde que se congeló y su movimiento de deuda coincide hoy."""
    if pase.borrado_en is not None or pase.estado == PASE_RECHAZADO or yo.usuario_id is None:
        return False
    if yo.id not in (pase.de_id, pase.a_id):
        return False
    if _tuvo_eventos_desde(db, grupo.id, "pase", pase.id, hasta):
        return False
    anot = db.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.pase_id == pase.id,
            AnotacionDivision.participante_id == yo.id,
            AnotacionDivision.usuario_id == yo.usuario_id,
        )
    )
    if anot is None:
        return False
    monto = Decimal(str(pase.monto)).quantize(CENTAVO)
    delta = monto if yo.id == pase.de_id else -monto
    return _movimiento_coincide(
        db, anot.movimiento_deuda_id, grupo.id, yo.usuario_id, delta, pase.moneda
    )
