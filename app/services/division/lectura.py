"""
Armado de respuestas de lectura para grupos, gastos, pases e historial (7.14 D1).

La cantidad de consultas SQL es constante: no depende de cuántos grupos, gastos o eventos haya.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.division import ModoReparto
from app.models.division import (
    GASTO_EN_DUDA,
    GASTO_PENDIENTE,
    GRUPO_ACTIVO,
    ROL_MIRA,
    AnotacionDivision,
    ConsumoItemDivision,
    EventoDivision,
    GastoDivision,
    GrupoDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.services.division import anotar_lectura as al
from app.services.division.acceso import personas_con_acceso, puede_editar_item
from app.services.division.ajustes import ajuste_dict
from app.services.division.anotar_borrado import tiene_anotado
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.consumos import resumen_sin_marcar_gasto
from app.services.division.lectura_pases import evento_dict, listar_historial
from app.services.division.liquidacion import liquidar_grupos
from app.services.division.participantes import personas_del_grupo

__all__ = ["detalle_gasto", "detalle_grupo", "listar_gastos", "listar_grupos", "listar_historial"]


def _q(valor: Decimal) -> Decimal:
    return Decimal(valor).quantize(CENTAVO)


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def _personas_mapa(
    db: Session, grupo_id: UUID
) -> tuple[list[ParticipanteDivision], dict[UUID, str], dict[UUID, int]]:
    personas = personas_del_grupo(db, grupo_id)
    return personas, {p.id: p.nombre for p in personas}, {p.id: i for i, p in enumerate(personas)}


def listar_grupos(
    db: Session, usuario_id: UUID, estado: str = GRUPO_ACTIVO
) -> list[dict[str, Any]]:
    """Grupos donde soy participante activo por estado, lo más nuevo primero."""
    filas = db.execute(
        select(GrupoDivision, ParticipanteDivision.id, ParticipanteDivision.rol)
        .join(ParticipanteDivision, ParticipanteDivision.grupo_id == GrupoDivision.id)
        .where(
            ParticipanteDivision.usuario_id == usuario_id,
            ParticipanteDivision.activo.is_(True),
            GrupoDivision.estado == estado,
        )
    ).all()
    if not filas:
        return []

    grupos = [g for g, _, _ in filas]
    mi_pid = {g.id: pid for g, pid, _ in filas}
    mi_rol = {g.id: rol for g, _, rol in filas}
    gids = [g.id for g in grupos]
    activas = dict(
        db.execute(
            select(ParticipanteDivision.grupo_id, func.count(ParticipanteDivision.id))
            .where(ParticipanteDivision.grupo_id.in_(gids), ParticipanteDivision.activo.is_(True))
            .group_by(ParticipanteDivision.grupo_id)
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
                "mi_rol": mi_rol[g.id],
                "personas": int(activas.get(g.id, 0)),
                "mis_saldos": mis_saldos,
                "ultimo_cambio": ultimo,
            },
        ))
    items.sort(key=lambda par: (par[0], par[1]), reverse=True)
    return [item for _, _, item in items]


def detalle_grupo(
    db: Session,
    grupo: GrupoDivision,
    yo: Optional[ParticipanteDivision],
    *,
    rol_efectivo: Optional[str] = None,
) -> dict[str, Any]:
    """Detalle del grupo con sus personas, saldos por moneda y pases mínimos pendientes."""
    personas, nombres, _ = _personas_mapa(db, grupo.id)
    con_acceso = personas_con_acceso(db, grupo.id)
    estados_g = dict(
        db.execute(
            select(GastoDivision.estado, func.count(GastoDivision.id))
            .where(
                GastoDivision.grupo_id == grupo.id,
                GastoDivision.borrado_en.is_(None),
                GastoDivision.estado.in_((GASTO_PENDIENTE, GASTO_EN_DUDA)),
            )
            .group_by(GastoDivision.estado)
        ).all()
    )
    ultimo = (
        db.scalar(
            select(func.max(EventoDivision.fecha_creacion)).where(
                EventoDivision.grupo_id == grupo.id
            )
        )
        or grupo.fecha_creacion
    )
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
    con_cuenta = yo is not None and yo.usuario_id is not None
    mi_rol = rol_efectivo if rol_efectivo is not None else (yo.rol if yo is not None else ROL_MIRA)
    return {
        "id": grupo.id, "nombre": grupo.nombre, "moneda": grupo.moneda,
        "estado": grupo.estado, "version": grupo.version,
        "mi_participante_id": yo.id if yo is not None else None,
        "mi_rol": mi_rol, "aprueba_dueno": grupo.aprueba_dueno,
        "editan": grupo.editan, "resuelven": grupo.resuelven,
        "por_aprobar": int(estados_g.get(GASTO_PENDIENTE, 0)),
        "en_duda": int(estados_g.get(GASTO_EN_DUDA, 0)),
        "ultimo_cambio": ultimo,
        "mis_avisos": yo.avisos if yo is not None else None,
        "mi_alias_cobro": yo.alias_cobro if yo is not None else None,
        "tiene_anotado": tiene_anotado(db, grupo.id, yo.usuario_id) if con_cuenta else False,
        "mi_anotar": yo.anotar if yo is not None else None,
        "por_decidir": al.contar_por_decidir(db, grupo.id, yo.id, yo.usuario_id) if con_cuenta else 0,
        "personas": [
            {
                "id": p.id, "nombre": p.nombre, "peso": _q(p.peso), "rol": p.rol,
                "activo": p.activo, "alias_cobro": p.alias_cobro,
                "con_acceso": p.id in con_acceso,
            }
            for p in personas
        ],
        "monedas": monedas,
    }


def _resumen_gasto(
    grupo: GrupoDivision, yo: Optional[ParticipanteDivision], gasto: GastoDivision,
    pagadores: list[PagadorGastoDivision], mi_parte: Optional[Decimal],
    nombres: dict[UUID, str], orden: dict[UUID, int],
    anots: list[AnotacionDivision] | None = None, *, rol_efectivo: Optional[str] = None,
) -> dict[str, Any]:
    pags = sorted(pagadores, key=lambda p: orden[p.participante_id])
    duda = (
        {
            "participante_id": gasto.duda_por_id,
            "nombre": nombres[gasto.duda_por_id],
            "motivo": gasto.duda_motivo,
        }
        if gasto.estado == GASTO_EN_DUDA and gasto.duda_por_id is not None
        else None
    )
    con_cuenta = yo is not None and yo.usuario_id is not None
    return {
        "id": gasto.id, "descripcion": gasto.descripcion, "categoria": gasto.categoria,
        "subcategoria": gasto.subcategoria, "fecha": gasto.fecha, "moneda": gasto.moneda,
        "total": _q(gasto.total), "modo": gasto.modo, "estado": gasto.estado,
        "version": gasto.version, "cargado_por_id": gasto.cargado_por_id,
        "cargado_por": nombres[gasto.cargado_por_id],
        "puedo_editar": puede_editar_item(grupo, yo, gasto.cargado_por_id, rol=rol_efectivo),
        "duda": duda,
        "pagadores": [
            {
                "participante_id": p.participante_id, "nombre": nombres[p.participante_id],
                "monto": _q(p.monto),
            }
            for p in pags
        ],
        "mi_parte": _q(mi_parte) if mi_parte is not None else None,
        "mi_anotacion": al.anotacion_gasto_dict(gasto, pagadores, yo.id, anots) if con_cuenta else None,
        "eliminado_en": gasto.borrado_en,
        "eliminado_por": nombres.get(gasto.borrado_por_id) if gasto.borrado_por_id else None,
    }


def listar_gastos(
    db: Session, grupo: GrupoDivision, yo: Optional[ParticipanteDivision],
    limite: int = 50, desde: int = 0, eliminados: bool = False,
    *, rol_efectivo: Optional[str] = None,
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
    mi_parte: Optional[dict[UUID, Decimal]] = None
    anots: dict[UUID, list[AnotacionDivision]] = {}
    if yo is not None:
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
        if yo.usuario_id is not None:
            anots = al.anotaciones_por_gastos(db, gasto_ids, yo.id, yo.usuario_id)
    return {
        "total": total,
        "gastos": [
            _resumen_gasto(
                grupo, yo, g, pags_map[g.id],
                mi_parte.get(g.id, CERO) if mi_parte is not None else None,
                nombres, orden, anots.get(g.id), rol_efectivo=rol_efectivo,
            )
            for g in gastos
        ],
    }


def detalle_gasto(
    db: Session, grupo: GrupoDivision, yo: Optional[ParticipanteDivision], gasto: GastoDivision,
    *, rol_efectivo: Optional[str] = None,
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
    mi_parte: Optional[Decimal] = None
    anots_g: list[AnotacionDivision] = []
    if yo is not None:
        mia = next((pt for pt in partes if pt.participante_id == yo.id), None)
        mi_parte = mia.monto + mia.ajuste - mia.reintegro if mia is not None else CERO
        if yo.usuario_id is not None:
            anots_g = al.anotaciones_por_gastos(db, [gasto.id], yo.id, yo.usuario_id).get(gasto.id, [])
    anot = next((a for a in anots_g if a.medio == 0), None)
    base = _resumen_gasto(
        grupo, yo, gasto, pagadores, mi_parte, nombres, orden, anots_g, rol_efectivo=rol_efectivo
    )
    diferencia = (
        _q(Decimal(gasto.total) - sum((Decimal(it.monto) for it in items), CERO))
        if gasto.modo == ModoReparto.ITEMS.value
        else _q(CERO)
    )
    base.update({
        "turno": gasto.turno,
        "diferencia": diferencia,
        "sin_marcar": resumen_sin_marcar_gasto(gasto, items, cons_map, partes, nombres),
        "partes": [
            {
                "participante_id": pt.participante_id, "nombre": nombres[pt.participante_id],
                "peso": _q(pt.peso), "valor": _q(pt.valor) if pt.valor is not None else None,
                "no_paga": pt.no_paga, "monto": _q(pt.monto), "sin_marcar": pt.sin_marcar,
            }
            for pt in partes
        ],
        "reintegro": al.reintegro_dict(
            db, gasto, partes, nombres, yo.id if yo is not None else gasto.cargado_por_id, anot
        ),
        "ajuste": ajuste_dict(gasto, partes, nombres),
        "items": [
            {
                "id": it.id, "orden": it.orden, "tipo": it.tipo,
                "descripcion": it.descripcion, "monto": _q(it.monto), "forma": it.forma,
                "unidades": it.unidades,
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
        "historial": [evento_dict(ev, nombres) for ev in eventos],
    })
    return base
