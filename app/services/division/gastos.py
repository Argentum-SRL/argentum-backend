"""
Alta, edición, borrado y restauración de gastos de un grupo de división (7.14 D1).

Cada gasto guarda pagadores, partes (con su peso, valor, no_paga y monto del motor), items
(consumos primero y extras después) y consumos por item. Todas las escrituras hacen flush y
nunca commit; dejan su evento con la foto completa del gasto.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.catalogo_categorias import obtener_categoria, obtener_subcategoria
from app.core.division import ModoReparto
from app.models.division import (
    GASTO_FIRME,
    ITEM_CONSUMO,
    ConsumoItemDivision,
    GastoDivision,
    GrupoDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.models.usuario import Moneda
from app.services.division import ajustes as aj, errores
from app.services.division.acceso import gasto_del_grupo
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.services.division.participantes import personas_del_grupo
from app.services.division.reintegros import reintegro_con_partes_nuevas
from app.services.division.reparto_gasto import (
    ConsumoEntrada,
    ExtraEntrada,
    PagadorEntrada,
    ParteEntrada,
    RepartoArmado,
    armar_reparto,
)
from app.utils.fecha import hoy_argentina


@dataclass(frozen=True)
class DatosGasto:
    descripcion: str
    total: Decimal
    modo: ModoReparto = ModoReparto.IGUALES
    categoria: Optional[str] = None
    subcategoria: Optional[str] = None
    fecha: Optional[date] = None
    moneda: Optional[Moneda] = None
    pagadores: tuple[PagadorEntrada, ...] = ()
    partes: tuple[ParteEntrada, ...] = ()
    consumos: tuple[ConsumoEntrada, ...] = ()
    extras: tuple[ExtraEntrada, ...] = ()
    ajuste: Any = None


def _dec(valor: Decimal) -> str:
    return str(Decimal(valor).quantize(CENTAVO))


def _validar_categoria(
    categoria: Optional[str], subcategoria: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    """Valida categoría y subcategoría contra el catálogo de egresos (sin las de sistema)."""
    if categoria is None and subcategoria is None:
        return None, None
    if categoria is None:
        raise ErrorDivision(errores.CATEGORIA_NO_ESTA)
    cat = obtener_categoria(categoria, "egreso")
    if cat is None:
        raise ErrorDivision(errores.CATEGORIA_NO_ESTA)
    if subcategoria is None:
        return cat.nombre, None
    sub = obtener_subcategoria(cat.nombre, subcategoria, "egreso")
    if sub is None or sub.es_sistema:
        raise ErrorDivision(errores.CATEGORIA_NO_ESTA)
    return cat.nombre, sub.nombre


def _validar_comunes(
    grupo: GrupoDivision, datos: DatosGasto
) -> tuple[str, Optional[str], Optional[str], date, Moneda]:
    descripcion = " ".join((datos.descripcion or "").split())
    if not descripcion:
        raise ErrorDivision(errores.FALTA_DESCRIPCION)
    hoy = hoy_argentina()
    fecha_gasto = datos.fecha if datos.fecha is not None else hoy
    if fecha_gasto > hoy:
        raise ErrorDivision(errores.FECHA_FUTURA)
    moneda = datos.moneda if datos.moneda is not None else grupo.moneda
    categoria, subcategoria = _validar_categoria(datos.categoria, datos.subcategoria)
    return descripcion, categoria, subcategoria, fecha_gasto, moneda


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
    items: Sequence[tuple[str, Optional[str], Decimal, str, dict[UUID, Decimal]]],
    personas: Sequence[ParticipanteDivision],
    ajuste_foto: Optional[dict[str, Any]] = None,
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
            {
                "tipo": tipo,
                "descripcion": desc,
                "monto": _dec(monto),
                "forma": forma,
                "consumen": [
                    {"id": str(cid), "nombre": nombres[cid], "peso": _dec(consumen[cid])}
                    for cid in sorted(consumen, key=lambda x: orden[x])
                ],
            }
            for tipo, desc, monto, forma, consumen in items
        ],
    }
    if ajuste_foto is not None:
        foto["ajuste"] = ajuste_foto
    return foto


def _foto_desde_armado(
    desc: str, cat: Optional[str], sub: Optional[str], fecha: date, mon: Moneda,
    total: Decimal, modo: ModoReparto, rep: RepartoArmado,
    personas: Sequence[ParticipanteDivision], ajuste: Optional[aj.AjusteResuelto] = None,
) -> dict[str, Any]:
    partes = [(pt.participante_id, pt.peso, pt.valor, pt.no_paga, pt.monto) for pt in rep.partes]
    items: list[tuple[str, Optional[str], Decimal, str, dict[UUID, Decimal]]] = [
        (ITEM_CONSUMO, c.descripcion, c.monto, ITEM_CONSUMO, c.consumen) for c in rep.consumos
    ]
    items.extend((e.tipo.value, e.descripcion, e.monto, e.forma.value, {}) for e in rep.extras)
    aj_f = aj.foto_ajuste_resuelto(ajuste, {p.id: p.nombre for p in personas})
    return foto_gasto(
        desc, cat, sub, fecha, mon, total, modo.value, rep.pagadores, partes, items, personas, aj_f
    )


def _foto_desde_db(
    db: Session, gasto: GastoDivision, personas: Sequence[ParticipanteDivision]
) -> tuple[dict[str, Any], set[UUID]]:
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
        (it.tipo, it.descripcion, Decimal(it.monto), it.forma, cons_map[it.id]) for it in its_r
    ]
    foto = foto_gasto(
        gasto.descripcion, gasto.categoria, gasto.subcategoria, gasto.fecha, gasto.moneda,
        Decimal(gasto.total), gasto.modo, pagadores, partes, items, personas,
        aj.foto_ajuste_de(gasto, personas),
    )
    return foto, ids_usados


def _guardar_hijos(
    db: Session, gasto_id: UUID, rep: RepartoArmado,
    reintegros: Optional[dict[UUID, Decimal]] = None,
    ajustes_partes: Optional[dict[UUID, Decimal]] = None,
) -> None:
    de_cada_uno, aj_cada_uno = reintegros or {}, ajustes_partes or {}
    db.add_all([
        PagadorGastoDivision(gasto_id=gasto_id, participante_id=pid, monto=monto)
        for pid, monto in rep.pagadores.items()
    ])
    db.add_all([
        ParteGastoDivision(
            gasto_id=gasto_id, participante_id=pt.participante_id, peso=pt.peso,
            valor=pt.valor, no_paga=pt.no_paga, monto=pt.monto,
            reintegro=de_cada_uno.get(pt.participante_id, CERO),
            ajuste=aj_cada_uno.get(pt.participante_id, CERO),
        )
        for pt in rep.partes
    ])
    orden = 0
    for c in rep.consumos:
        item = ItemGastoDivision(
            gasto_id=gasto_id, orden=orden, tipo=ITEM_CONSUMO,
            descripcion=c.descripcion, monto=c.monto, forma=ITEM_CONSUMO,
        )
        db.add(item)
        db.flush()
        if c.consumen:
            db.add_all([
                ConsumoItemDivision(item_id=item.id, participante_id=pid, peso=peso)
                for pid, peso in c.consumen.items()
            ])
        orden += 1
    for e in rep.extras:
        db.add(ItemGastoDivision(
            gasto_id=gasto_id, orden=orden, tipo=e.tipo.value,
            descripcion=e.descripcion, monto=e.monto, forma=e.forma.value,
        ))
        orden += 1
    db.flush()


def _siguiente_turno(db: Session, grupo_id: UUID) -> int:
    """Cantidad de gastos ya cargados en el grupo, contando también los eliminados."""
    return int(
        db.scalar(select(func.count(GastoDivision.id)).where(GastoDivision.grupo_id == grupo_id))
        or 0
    )


def crear_gasto(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision, datos: DatosGasto
) -> GastoDivision:
    """Crea un gasto firme, guarda el reparto del motor y registra el evento gasto_cargado."""
    desc, cat, sub, fecha_gasto, moneda = _validar_comunes(grupo, datos)
    personas = personas_del_grupo(db, grupo.id)
    turno = _siguiente_turno(db, grupo.id)
    total_q = Decimal(datos.total).quantize(CENTAVO)

    reparto = armar_reparto(
        personas, total_q, datos.modo, datos.pagadores, datos.partes, datos.consumos,
        datos.extras, turno=turno,
    )
    ajuste = aj.resolver_ajuste(
        datos.ajuste, quien.id, reparto.pagadores,
        {pt.participante_id: pt.monto for pt in reparto.partes}, {p.id for p in personas}, turno,
    )
    gasto = GastoDivision(
        grupo_id=grupo.id, descripcion=desc, categoria=cat, subcategoria=sub,
        fecha=fecha_gasto, moneda=moneda, total=total_q, modo=datos.modo.value,
        turno=turno, estado=GASTO_FIRME, cargado_por_id=quien.id,
    )
    aj.aplicar_ajuste_a_gasto(gasto, ajuste)
    db.add(gasto)
    db.flush()
    _guardar_hijos(db, gasto.id, reparto, ajustes_partes=ajuste.partes if ajuste else None)
    foto = _foto_desde_armado(
        desc, cat, sub, fecha_gasto, moneda, total_q, datos.modo, reparto, personas, ajuste
    )
    anotar(db, grupo, quien, "gasto_cargado", "gasto", gasto.id, despues=foto)
    return gasto


def categoria_del_gasto(
    db: Session, grupo: GrupoDivision, gasto_id: UUID
) -> tuple[Optional[str], Optional[str]]:
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    return gasto.categoria, gasto.subcategoria


def cambiar_gasto(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision,
    gasto_id: UUID, version: int, datos: DatosGasto,
) -> GastoDivision:
    """Reemplaza el gasto conservando id, turno, estado, cargado_por y fecha_creacion."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.GASTO_ELIMINADO, 409)
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)

    desc, cat, sub, fecha_gasto, moneda = _validar_comunes(grupo, datos)
    personas = personas_del_grupo(db, grupo.id)
    antes, permitidas_inactivas = _foto_desde_db(db, gasto, personas)
    total_q = Decimal(datos.total).quantize(CENTAVO)

    reparto = armar_reparto(
        personas, total_q, datos.modo, datos.pagadores, datos.partes, datos.consumos,
        datos.extras, turno=gasto.turno, permitidas_inactivas=permitidas_inactivas,
    )
    partes_map = {pt.participante_id: pt.monto for pt in reparto.partes}
    ajuste = aj.resolver_ajuste(
        datos.ajuste, quien.id, reparto.pagadores, partes_map, {p.id for p in personas},
        gasto.turno, gasto_actual=gasto,
    )
    despues = _foto_desde_armado(
        desc, cat, sub, fecha_gasto, moneda, total_q, datos.modo, reparto, personas, ajuste
    )
    if despues == antes:
        return gasto
    pags_r, pars_r = aj.pagadores_y_partes_con_ajuste(reparto.pagadores, partes_map, ajuste)
    reintegros = reintegro_con_partes_nuevas(gasto, pags_r, pars_r)

    gasto.descripcion, gasto.categoria, gasto.subcategoria = desc, cat, sub
    gasto.fecha, gasto.moneda, gasto.total = fecha_gasto, moneda, total_q
    gasto.modo = datos.modo.value
    aj.aplicar_ajuste_a_gasto(gasto, ajuste)
    gasto.version += 1

    item_ids = select(ItemGastoDivision.id).where(ItemGastoDivision.gasto_id == gasto.id)
    for modelo, cond in (
        (ConsumoItemDivision, ConsumoItemDivision.item_id.in_(item_ids)),
        (ItemGastoDivision, ItemGastoDivision.gasto_id == gasto.id),
        (ParteGastoDivision, ParteGastoDivision.gasto_id == gasto.id),
        (PagadorGastoDivision, PagadorGastoDivision.gasto_id == gasto.id),
    ):
        db.execute(delete(modelo).where(cond), execution_options={"synchronize_session": False})
    db.flush()
    _guardar_hijos(db, gasto.id, reparto, reintegros, ajuste.partes if ajuste else None)
    anotar(db, grupo, quien, "gasto_cambiado", "gasto", gasto.id, antes=antes, despues=despues)
    return gasto


def eliminar_gasto(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    """Marca un gasto como eliminado (se puede restaurar). Si ya lo estaba, no hace nada."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        return gasto
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)
    antes, _ = _foto_desde_db(db, gasto, personas_del_grupo(db, grupo.id))
    gasto.borrado_en = datetime.now(timezone.utc)
    gasto.borrado_por_id = quien.id
    gasto.version += 1
    db.flush()
    anotar(db, grupo, quien, "gasto_eliminado", "gasto", gasto.id, antes=antes)
    return gasto


def restaurar_gasto(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    """Restaura un gasto eliminado. Si ya estaba activo, no hace nada."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is None:
        return gasto
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)
    gasto.borrado_en = None
    gasto.borrado_por_id = None
    gasto.version += 1
    db.flush()
    despues, _ = _foto_desde_db(db, gasto, personas_del_grupo(db, grupo.id))
    anotar(db, grupo, quien, "gasto_restaurado", "gasto", gasto.id, despues=despues)
    return gasto
