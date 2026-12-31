"""
Foto completa de un gasto para los eventos del historial (7.14 D1).

Montos y pesos con 2 decimales y personas en el orden del grupo. No escribe nada.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.division import ModoReparto
from app.models.division import (
    ITEM_CONSUMO,
    ConsumoItemDivision,
    GastoDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.models.usuario import Moneda
from app.services.division import ajustes as aj
from app.services.division.calculo import CENTAVO
from app.services.division.reparto_gasto import RepartoArmado


def _dec(valor: Decimal) -> str:
    return str(Decimal(valor).quantize(CENTAVO))


def _item_foto(
    tipo: str,
    desc: Optional[str],
    monto: Decimal,
    forma: str,
    consumen: dict[UUID, Decimal],
    unidades: Optional[int],
    nombres: dict[UUID, str],
    orden: dict[UUID, int],
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "tipo": tipo,
        "descripcion": desc,
        "monto": _dec(monto),
        "forma": forma,
        "consumen": [
            {"id": str(cid), "nombre": nombres[cid], "peso": _dec(consumen[cid])}
            for cid in sorted(consumen, key=lambda x: orden[x])
        ],
    }
    if unidades is not None:
        item["unidades"] = unidades
    return item


def foto_gasto(
    descripcion: str,
    categoria: Optional[str],
    subcategoria: Optional[str],
    fecha: date,
    moneda: Moneda,
    total: Decimal,
    modo: str,
    pagadores: dict[UUID, Decimal],
    partes: Sequence[tuple[UUID, Decimal, Optional[Decimal], bool, Decimal]],
    items: Sequence[tuple[str, Optional[str], Decimal, str, dict[UUID, Decimal], Optional[int]]],
    personas: Sequence[ParticipanteDivision],
    ajuste_foto: Optional[dict[str, Any]] = None,
    sin_marcar: Sequence[UUID] = (),
) -> dict[str, Any]:
    """Dict JSON del gasto para los eventos, con montos/pesos en 2 decimales y orden del grupo."""
    nombres = {p.id: p.nombre for p in personas}
    orden = {p.id: i for i, p in enumerate(personas)}
    foto = {
        "descripcion": descripcion,
        "categoria": categoria,
        "subcategoria": subcategoria,
        "fecha": fecha.isoformat(),
        "moneda": moneda.value,
        "total": _dec(total),
        "modo": modo,
        "pagadores": [
            {"id": str(pid), "nombre": nombres[pid], "monto": _dec(pagadores[pid])}
            for pid in sorted(pagadores, key=lambda x: orden[x])
        ],
        "partes": [
            {
                "id": str(pid),
                "nombre": nombres[pid],
                "peso": _dec(peso),
                "valor": _dec(valor) if valor is not None else None,
                "no_paga": no_paga,
                "monto": _dec(monto),
            }
            for pid, peso, valor, no_paga, monto in sorted(partes, key=lambda r: orden[r[0]])
        ],
        "items": [
            _item_foto(tipo, desc, monto, forma, consumen, unidades, nombres, orden)
            for tipo, desc, monto, forma, consumen, unidades in items
        ],
    }
    if ajuste_foto is not None:
        foto["ajuste"] = ajuste_foto
    if sin_marcar:
        foto["sin_marcar"] = [
            {"id": str(pid), "nombre": nombres[pid]}
            for pid in sorted(sin_marcar, key=lambda x: orden[x])
        ]
    return foto


def foto_desde_armado(
    desc: str, cat: Optional[str], sub: Optional[str], fecha: date, mon: Moneda,
    total: Decimal, modo: ModoReparto, rep: RepartoArmado,
    personas: Sequence[ParticipanteDivision], ajuste: Optional[aj.AjusteResuelto] = None,
) -> dict[str, Any]:
    """Foto de un gasto recién armado, antes de guardar sus filas."""
    partes = [(pt.participante_id, pt.peso, pt.valor, pt.no_paga, pt.monto) for pt in rep.partes]
    items: list[tuple[str, Optional[str], Decimal, str, dict[UUID, Decimal], Optional[int]]] = [
        (ITEM_CONSUMO, c.descripcion, c.monto, ITEM_CONSUMO, c.consumen, c.unidades)
        for c in rep.consumos
    ]
    items.extend((e.tipo.value, e.descripcion, e.monto, e.forma.value, {}, None) for e in rep.extras)
    aj_f = aj.foto_ajuste_resuelto(ajuste, {p.id: p.nombre for p in personas})
    sin_marcar = [pt.participante_id for pt in rep.partes if pt.sin_marcar]
    return foto_gasto(
        desc, cat, sub, fecha, mon, total, modo.value, rep.pagadores, partes, items, personas,
        aj_f, sin_marcar,
    )


def foto_desde_db(
    db: Session, gasto: GastoDivision, personas: Sequence[ParticipanteDivision]
) -> tuple[dict[str, Any], set[UUID]]:
    """Foto del gasto guardado y las personas que aparecen en él."""
    pags_r = db.scalars(
        select(PagadorGastoDivision).where(PagadorGastoDivision.gasto_id == gasto.id)
    ).all()
    pts_r = db.scalars(
        select(ParteGastoDivision).where(ParteGastoDivision.gasto_id == gasto.id)
    ).all()
    its_r = db.scalars(
        select(ItemGastoDivision)
        .where(ItemGastoDivision.gasto_id == gasto.id)
        .order_by(ItemGastoDivision.orden, ItemGastoDivision.id)
    ).all()
    item_ids = [it.id for it in its_r]
    cons_map: dict[UUID, dict[UUID, Decimal]] = {iid: {} for iid in item_ids}
    ids_usados: set[UUID] = set()
    if item_ids:
        for c in db.scalars(
            select(ConsumoItemDivision).where(ConsumoItemDivision.item_id.in_(item_ids))
        ).all():
            cons_map[c.item_id][c.participante_id] = Decimal(c.peso)
            ids_usados.add(c.participante_id)

    pagadores = {p.participante_id: Decimal(p.monto) for p in pags_r}
    partes = [
        (pt.participante_id, Decimal(pt.peso), pt.valor, pt.no_paga, Decimal(pt.monto))
        for pt in pts_r
    ]
    ids_usados.update(pagadores)
    ids_usados.update(pt[0] for pt in partes)
    ids_usados.update({gasto.ajuste_participante_id} - {None})
    items = [
        (it.tipo, it.descripcion, Decimal(it.monto), it.forma, cons_map[it.id], it.unidades)
        for it in its_r
    ]
    sin_marcar = [pt.participante_id for pt in pts_r if pt.sin_marcar]
    foto = foto_gasto(
        gasto.descripcion, gasto.categoria, gasto.subcategoria, gasto.fecha, gasto.moneda,
        Decimal(gasto.total), gasto.modo, pagadores, partes, items, personas,
        aj.foto_ajuste_de(gasto, personas), sin_marcar,
    )
    return foto, ids_usados
