"""
Armado de respuestas de lectura para grupos, gastos, pases e historial (7.14 D1).

La cantidad de consultas SQL es constante: no depende de cuántos grupos, gastos o eventos haya.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.division import ModoReparto
from app.models.division import (
    GRUPO_ACTIVO,
    AnotacionDivision,
    ConsumoItemDivision,
    EventoDivision,
    GastoDivision,
    GrupoDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.services.division import anotar_lectura as al
from app.services.division.ajustes import ajuste_dict
from app.services.division.anotar_borrado import tiene_anotado
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.liquidacion import liquidar_grupos
from app.services.division.participantes import personas_del_grupo
from app.services.division.textos import texto_evento


def _q(valor: Decimal) -> Decimal:
    return Decimal(valor).quantize(CENTAVO)


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def _evento_dict(ev: EventoDivision, nombres: dict[UUID, str]) -> dict[str, Any]:
    quien = nombres.get(ev.participante_id) if ev.participante_id else None
    return {
        "id": ev.id, "fecha": ev.fecha_creacion, "quien": quien, "tipo": ev.tipo,
        "entidad": ev.entidad, "entidad_id": ev.entidad_id,
        "texto": texto_evento(ev.tipo, quien, ev.antes, ev.despues),
        "antes": ev.antes, "despues": ev.despues,
    }


def _personas_mapa(
    db: Session, grupo_id: UUID
) -> tuple[list[ParticipanteDivision], dict[UUID, str], dict[UUID, int]]:
    personas = personas_del_grupo(db, grupo_id)
    return personas, {p.id: p.nombre for p in personas}, {p.id: i for i, p in enumerate(personas)}


def listar_grupos(
    db: Session, usuario_id: UUID, estado: str = GRUPO_ACTIVO
) -> list[dict[str, Any]]:
    """Grupos del usuario por estado, ordenados por último cambio (lo más nuevo primero)."""
    grupos = list(
        db.scalars(
            select(GrupoDivision).where(
                GrupoDivision.dueno_id == usuario_id, GrupoDivision.estado == estado
            )
        ).all()
    )
    if not grupos:
        return []

    gids = [g.id for g in grupos]
    activas = dict(
        db.execute(
            select(ParticipanteDivision.grupo_id, func.count(ParticipanteDivision.id))
            .where(ParticipanteDivision.grupo_id.in_(gids), ParticipanteDivision.activo.is_(True))
            .group_by(ParticipanteDivision.grupo_id)
        ).all()
    )
    mi_pid = dict(
        db.execute(
            select(ParticipanteDivision.grupo_id, ParticipanteDivision.id).where(
                ParticipanteDivision.grupo_id.in_(gids),
                ParticipanteDivision.usuario_id == usuario_id,
            )
        ).all()
    )
    ultimos = dict(
        db.execute(
            select(EventoDivision.grupo_id, func.max(EventoDivision.fecha_creacion))
            .where(EventoDivision.grupo_id.in_(gids))
            .group_by(EventoDivision.grupo_id)
        ).all()
    )
    liqs = liquidar_grupos(db, gids, con_pases=False)

    items = []
    for g in grupos:
        pid = mi_pid.get(g.id)
        mis_saldos = [
            {"moneda": m.moneda, "saldo": _q(m.saldos.get(pid, CERO))}
            for m in liqs.get(g.id, [])
        ]
        ultimo = ultimos.get(g.id) or g.fecha_creacion
        items.append((
            _utc(ultimo),
            str(g.id),
            {
                "id": g.id,
                "nombre": g.nombre,
                "moneda": g.moneda,
                "estado": g.estado,
                "personas": int(activas.get(g.id, 0)),
                "mis_saldos": mis_saldos,
                "ultimo_cambio": ultimo,
            },
        ))
    items.sort(key=lambda par: (par[0], par[1]), reverse=True)
    return [item for _, _, item in items]


def detalle_grupo(db: Session, grupo: GrupoDivision, yo: ParticipanteDivision) -> dict[str, Any]:
    """Detalle del grupo con sus personas, saldos por moneda y pases mínimos pendientes."""
    personas, nombres, _ = _personas_mapa(db, grupo.id)
    liq_monedas = liquidar_grupos(
        db, [grupo.id], personas_por_grupo={grupo.id: [p.id for p in personas]}, con_pases=True
    ).get(grupo.id, [])

    monedas = [
        {
            "moneda": liq.moneda,
            "gastado": _q(liq.gastado),
            "saldos": [
                {"participante_id": p.id, "nombre": p.nombre, "saldo": _q(liq.saldos[p.id])}
                for p in personas
                if p.activo or liq.saldos[p.id] != CERO
            ],
            "pases": [
                {
                    "de_id": ps.de, "de": nombres[ps.de],
                    "a_id": ps.a, "a": nombres[ps.a], "monto": _q(ps.monto),
                }
                for ps in liq.pases
            ],
        }
        for liq in liq_monedas
    ]
    return {
        "id": grupo.id, "nombre": grupo.nombre, "moneda": grupo.moneda,
        "estado": grupo.estado, "version": grupo.version, "mi_participante_id": yo.id,
        "tiene_anotado": tiene_anotado(db, grupo.id, yo.usuario_id),
        "mi_anotar": yo.anotar, "por_decidir": al.contar_por_decidir(db, grupo.id, yo.id),
        "personas": [
            {"id": p.id, "nombre": p.nombre, "peso": _q(p.peso), "rol": p.rol, "activo": p.activo}
            for p in personas
        ],
        "monedas": monedas,
    }


def _resumen_gasto(
    gasto: GastoDivision, pagadores: list[PagadorGastoDivision], mi_parte: Decimal,
    nombres: dict[UUID, str], orden: dict[UUID, int], yo_id: UUID,
    anots: list[AnotacionDivision] | None = None,
) -> dict[str, Any]:
    pags = sorted(pagadores, key=lambda p: orden[p.participante_id])
    return {
        "id": gasto.id, "descripcion": gasto.descripcion, "categoria": gasto.categoria,
        "subcategoria": gasto.subcategoria, "fecha": gasto.fecha, "moneda": gasto.moneda,
        "total": _q(gasto.total), "modo": gasto.modo, "estado": gasto.estado,
        "version": gasto.version,
        "pagadores": [
            {
                "participante_id": p.participante_id, "nombre": nombres[p.participante_id],
                "monto": _q(p.monto),
            }
            for p in pags
        ],
        "mi_parte": _q(mi_parte),
        "mi_anotacion": al.anotacion_gasto_dict(gasto, pagadores, yo_id, anots),
        "eliminado_en": gasto.borrado_en,
        "eliminado_por": nombres.get(gasto.borrado_por_id) if gasto.borrado_por_id else None,
    }


def listar_gastos(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision,
    limite: int = 50, desde: int = 0, eliminados: bool = False,
) -> dict[str, Any]:
    """Lista paginada de gastos del grupo, lo más nuevo primero, con cantidad fija de queries."""
    cond = [GastoDivision.grupo_id == grupo.id]
    if not eliminados:
        cond.append(GastoDivision.borrado_en.is_(None))
    total = int(db.scalar(select(func.count(GastoDivision.id)).where(*cond)) or 0)
    gastos = list(
        db.scalars(
            select(GastoDivision)
            .where(*cond)
            .order_by(
                GastoDivision.fecha.desc(), GastoDivision.fecha_creacion.desc(),
                GastoDivision.id.desc(),
            )
            .offset(desde)
            .limit(limite)
        ).all()
    )
    if not gastos:
        return {"total": total, "gastos": []}

    _, nombres, orden = _personas_mapa(db, grupo.id)
    gasto_ids = [g.id for g in gastos]
    pags_map: dict[UUID, list[PagadorGastoDivision]] = {gid: [] for gid in gasto_ids}
    for pag in db.scalars(
        select(PagadorGastoDivision).where(PagadorGastoDivision.gasto_id.in_(gasto_ids))
    ).all():
        pags_map[pag.gasto_id].append(pag)
    mi_parte = dict(
        db.execute(
            select(
                ParteGastoDivision.gasto_id,
                ParteGastoDivision.monto + ParteGastoDivision.ajuste - ParteGastoDivision.reintegro,
            ).where(
                ParteGastoDivision.gasto_id.in_(gasto_ids),
                ParteGastoDivision.participante_id == yo.id,
            )
        ).all()
    )
    anots = al.anotaciones_por_gastos(db, gasto_ids, yo.id)
    return {
        "total": total,
        "gastos": [
            _resumen_gasto(
                g, pags_map[g.id], mi_parte.get(g.id, CERO), nombres, orden, yo.id, anots.get(g.id)
            )
            for g in gastos
        ],
    }


def detalle_gasto(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto: GastoDivision
) -> dict[str, Any]:
    """Detalle completo de un gasto con partes, items, historial propio y diferencia."""
    _, nombres, orden = _personas_mapa(db, grupo.id)
    pagadores = list(
        db.scalars(
            select(PagadorGastoDivision).where(PagadorGastoDivision.gasto_id == gasto.id)
        ).all()
    )
    partes = list(
        db.scalars(select(ParteGastoDivision).where(ParteGastoDivision.gasto_id == gasto.id)).all()
    )
    items = list(
        db.scalars(
            select(ItemGastoDivision)
            .where(ItemGastoDivision.gasto_id == gasto.id)
            .order_by(ItemGastoDivision.orden, ItemGastoDivision.id)
        ).all()
    )
    item_ids = [it.id for it in items]
    cons_map: dict[UUID, list[ConsumoItemDivision]] = {iid: [] for iid in item_ids}
    if item_ids:
        for c in db.scalars(
            select(ConsumoItemDivision).where(ConsumoItemDivision.item_id.in_(item_ids))
        ).all():
            cons_map[c.item_id].append(c)
    eventos = list(
        db.scalars(
            select(EventoDivision)
            .where(
                EventoDivision.grupo_id == grupo.id,
                EventoDivision.entidad == "gasto",
                EventoDivision.entidad_id == gasto.id,
            )
            .order_by(EventoDivision.fecha_creacion.desc(), EventoDivision.id.desc())
        ).all()
    )

    partes.sort(key=lambda p: orden[p.participante_id])
    mia = next((pt for pt in partes if pt.participante_id == yo.id), None)
    mi_parte = mia.monto + mia.ajuste - mia.reintegro if mia is not None else CERO
    anots_g = al.anotaciones_por_gastos(db, [gasto.id], yo.id).get(gasto.id, [])
    anot = next((a for a in anots_g if a.medio == 0), None)
    base = _resumen_gasto(gasto, pagadores, mi_parte, nombres, orden, yo.id, anots_g)
    diferencia = (
        _q(Decimal(gasto.total) - sum((Decimal(it.monto) for it in items), CERO))
        if gasto.modo == ModoReparto.ITEMS.value
        else _q(CERO)
    )
    base.update({
        "turno": gasto.turno,
        "cargado_por": nombres[gasto.cargado_por_id],
        "diferencia": diferencia,
        "partes": [
            {
                "participante_id": pt.participante_id, "nombre": nombres[pt.participante_id],
                "peso": _q(pt.peso), "valor": _q(pt.valor) if pt.valor is not None else None,
                "no_paga": pt.no_paga, "monto": _q(pt.monto),
            }
            for pt in partes
        ],
        "reintegro": al.reintegro_dict(db, gasto, partes, nombres, yo.id, anot),
        "ajuste": ajuste_dict(gasto, partes, nombres),
        "items": [
            {
                "id": it.id, "orden": it.orden, "tipo": it.tipo,
                "descripcion": it.descripcion, "monto": _q(it.monto), "forma": it.forma,
                "consumen": [
                    {
                        "participante_id": c.participante_id,
                        "nombre": nombres[c.participante_id], "peso": _q(c.peso),
                    }
                    for c in sorted(cons_map[it.id], key=lambda x: orden[x.participante_id])
                ],
            }
            for it in items
        ],
        "historial": [_evento_dict(ev, nombres) for ev in eventos],
    })
    return base


def _pase_dict(
    pase: PaseDivision, nombres: dict[UUID, str], anot: AnotacionDivision | None = None
) -> dict[str, Any]:
    return {
        "id": pase.id, "de_id": pase.de_id, "de": nombres[pase.de_id],
        "a_id": pase.a_id, "a": nombres[pase.a_id], "monto": _q(pase.monto),
        "moneda": pase.moneda, "fecha": pase.fecha, "estado": pase.estado, "tipo": pase.tipo,
        "mi_anotacion": al.anotacion_dict(anot, pase.borrado_en is not None),
        "eliminado_en": pase.borrado_en,
        "eliminado_por": nombres.get(pase.borrado_por_id) if pase.borrado_por_id else None,
    }


def detalle_pase(
    db: Session, grupo: GrupoDivision, pase: PaseDivision, yo: ParticipanteDivision | None = None
) -> dict[str, Any]:
    """Un pase con los nombres actuales de quienes participan."""
    _, nombres, _ = _personas_mapa(db, grupo.id)
    anot = al.anotaciones_por_pases(db, [pase.id], yo.id).get(pase.id) if yo is not None else None
    return _pase_dict(pase, nombres, anot)


def listar_pases(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision | None = None,
    eliminados: bool = False,
) -> list[dict[str, Any]]:
    """Lista de pases hechos en el grupo, lo más nuevo primero."""
    cond = [PaseDivision.grupo_id == grupo.id]
    if not eliminados:
        cond.append(PaseDivision.borrado_en.is_(None))
    pases = list(
        db.scalars(
            select(PaseDivision)
            .where(*cond)
            .order_by(
                PaseDivision.fecha.desc(), PaseDivision.fecha_creacion.desc(), PaseDivision.id.desc()
            )
        ).all()
    )
    if not pases:
        return []
    _, nombres, _ = _personas_mapa(db, grupo.id)
    anots = al.anotaciones_por_pases(db, [p.id for p in pases], yo.id) if yo is not None else {}
    return [_pase_dict(ps, nombres, anots.get(ps.id)) for ps in pases]


def listar_historial(
    db: Session, grupo: GrupoDivision, limite: int = 50, desde: int = 0
) -> dict[str, Any]:
    """Historial paginado del grupo, lo más nuevo primero."""
    total = int(
        db.scalar(select(func.count(EventoDivision.id)).where(EventoDivision.grupo_id == grupo.id))
        or 0
    )
    eventos = list(
        db.scalars(
            select(EventoDivision)
            .where(EventoDivision.grupo_id == grupo.id)
            .order_by(EventoDivision.fecha_creacion.desc(), EventoDivision.id.desc())
            .offset(desde)
            .limit(limite)
        ).all()
    )
    if not eventos:
        return {"total": total, "eventos": []}
    _, nombres, _ = _personas_mapa(db, grupo.id)
    return {"total": total, "eventos": [_evento_dict(ev, nombres) for ev in eventos]}
