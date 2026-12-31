"""
Consumos por persona, resumen de lo que nadie marcó y vista previa de un gasto (7.14 D4).

- datos_desde_gasto: reconstruye un gasto guardado en DatosGasto (con la lista de ids de consumo).
- resumen_sin_marcar: arma el resumen y texto de lo que nadie marcó en los consumos.
- marcar_lo_mio: reemplaza solo las marcas de quien opera en un gasto por consumo y guarda vía
  acciones.accion_editar_gasto (evento "consumos_marcados").
- calcular_gasto: vista previa del reparto y del ajuste sin escribir nada en la base.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.models.division import (
    ITEM_CONSUMO,
    ConsumoItemDivision,
    GastoDivision,
    GrupoDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.services.division import ajustes, errores
from app.services.division.acceso import gasto_del_grupo
from app.services.division.ajustes import SIN_CAMBIO_AJUSTE
from app.services.division.calculo import CENTAVO, CERO, Consumo, lo_sin_marcar
from app.services.division.errores import ErrorDivision
from app.services.division.fotos_gasto import foto_desde_db
from app.services.division.gastos import DatosGasto
from app.services.division.participantes import personas_del_grupo
from app.services.division.reparto_gasto import (
    ConsumoEntrada,
    ConsumoPersonaEntrada,
    ExtraEntrada,
    PagadorEntrada,
    ParteEntrada,
    armar_reparto,
)
from app.services.division.textos import texto_sin_marcar


def datos_desde_gasto(db: Session, gasto: GastoDivision) -> tuple[DatosGasto, list[UUID]]:
    """Reconstruye un gasto guardado completo junto con los ids de sus consumos por orden."""
    pagadores = tuple(
        PagadorEntrada(pid, Decimal(monto))
        for pid, monto in db.execute(
            select(PagadorGastoDivision.participante_id, PagadorGastoDivision.monto).where(
                PagadorGastoDivision.gasto_id == gasto.id
            )
        ).all()
    )
    partes_filas = db.execute(
        select(
            ParteGastoDivision.participante_id,
            ParteGastoDivision.peso,
            ParteGastoDivision.valor,
            ParteGastoDivision.no_paga,
            ParteGastoDivision.sin_marcar,
        ).where(ParteGastoDivision.gasto_id == gasto.id)
    ).all()
    partes = tuple(
        ParteEntrada(
            pid,
            Decimal(peso),
            Decimal(valor) if valor is not None else None,
            bool(no_paga),
        )
        for pid, peso, valor, no_paga, _sm in partes_filas
    )
    sin_marcar = tuple(pid for pid, _p, _v, _np, sm in partes_filas if sm)

    items_filas = db.execute(
        select(
            ItemGastoDivision.id,
            ItemGastoDivision.tipo,
            ItemGastoDivision.descripcion,
            ItemGastoDivision.monto,
            ItemGastoDivision.forma,
            ItemGastoDivision.unidades,
        )
        .where(ItemGastoDivision.gasto_id == gasto.id)
        .order_by(ItemGastoDivision.orden, ItemGastoDivision.id)
    ).all()
    ids_consumo_raw = [iid for iid, tipo, *_ in items_filas if tipo == ITEM_CONSUMO]
    cons_map: dict[UUID, list[ConsumoPersonaEntrada]] = {iid: [] for iid in ids_consumo_raw}
    if ids_consumo_raw:
        for iid, pid, peso in db.execute(
            select(
                ConsumoItemDivision.item_id,
                ConsumoItemDivision.participante_id,
                ConsumoItemDivision.peso,
            ).where(ConsumoItemDivision.item_id.in_(ids_consumo_raw))
        ).all():
            cons_map[iid].append(ConsumoPersonaEntrada(pid, Decimal(peso)))

    consumos: list[ConsumoEntrada] = []
    ids_consumo: list[UUID] = []
    extras: list[ExtraEntrada] = []
    for iid, tipo, desc, monto, forma, unidades in items_filas:
        if tipo == ITEM_CONSUMO:
            ids_consumo.append(iid)
            consumos.append(
                ConsumoEntrada(Decimal(monto), desc, tuple(cons_map[iid]), unidades)
            )
        else:
            extras.append(ExtraEntrada(TipoExtra(tipo), Decimal(monto), FormaExtra(forma), desc))

    datos = DatosGasto(
        descripcion=gasto.descripcion,
        categoria=gasto.categoria,
        subcategoria=gasto.subcategoria,
        fecha=gasto.fecha,
        moneda=gasto.moneda,
        total=Decimal(gasto.total),
        modo=ModoReparto(gasto.modo),
        pagadores=pagadores,
        partes=partes,
        consumos=tuple(consumos),
        extras=tuple(extras),
        ajuste=SIN_CAMBIO_AJUSTE,
        sin_marcar=sin_marcar,
    )
    return datos, ids_consumo


def resumen_sin_marcar(
    consumos_motor: Sequence[Consumo],
    entre_ids: Sequence[UUID],
    nombres: Mapping[UUID, str],
    moneda: Any,
) -> Optional[dict[str, Any]]:
    """Resumen de lo que nadie marcó en un gasto por consumo, o None si está todo marcado."""
    renglones, monto = lo_sin_marcar(consumos_motor)
    if renglones == 0:
        return None
    entre = list(entre_ids)
    texto = texto_sin_marcar(monto, moneda, [nombres[pid] for pid in entre])
    return {
        "renglones": renglones,
        "monto": monto,
        "entre": entre,
        "texto": texto,
    }


def resumen_sin_marcar_gasto(
    gasto: GastoDivision,
    items: Sequence[ItemGastoDivision],
    cons_map: Mapping[UUID, Sequence[ConsumoItemDivision]],
    partes: Sequence[ParteGastoDivision],
    nombres: Mapping[UUID, str],
) -> Optional[dict[str, Any]]:
    """Resumen de lo sin marcar a partir de las filas ya leídas de un gasto."""
    if gasto.modo != ModoReparto.ITEMS.value:
        return None
    consumos_motor = [
        Consumo(
            Decimal(it.monto),
            {c.participante_id: Decimal(c.peso) for c in cons_map[it.id]},
            it.unidades,
        )
        for it in items
        if it.tipo == ITEM_CONSUMO
    ]
    entre_ids = [pt.participante_id for pt in partes if pt.sin_marcar]
    return resumen_sin_marcar(consumos_motor, entre_ids, nombres, gasto.moneda)


def marcar_lo_mio(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    marcas: Sequence[tuple[UUID, Optional[Decimal]]],
) -> GastoDivision:
    """Reemplaza todo lo que `yo` tenía marcado en un gasto por consumo sin tocar a los demás."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.GASTO_ELIMINADO, 409)
    if gasto.modo != ModoReparto.ITEMS.value:
        raise ErrorDivision(errores.GASTO_SIN_CONSUMOS, 400)

    datos_base, ids_consumo = datos_desde_gasto(db, gasto)
    ids_validos = set(ids_consumo)
    marcas_map: dict[UUID, Optional[Decimal]] = {}
    for item_id, cantidad in marcas:
        if item_id not in ids_validos:
            raise ErrorDivision(errores.GASTO_CAMBIO, 409)
        marcas_map[item_id] = cantidad

    consumos_nuevos: list[ConsumoEntrada] = []
    for iid, c in zip(ids_consumo, datos_base.consumos):
        otros = [cp for cp in c.consumen if cp.participante_id != yo.id]
        if iid in marcas_map:
            otros.append(ConsumoPersonaEntrada(yo.id, marcas_map[iid]))
        consumos_nuevos.append(ConsumoEntrada(c.monto, c.descripcion, tuple(otros), c.unidades))

    partes_nuevas = datos_base.partes
    if marcas_map and all(pt.participante_id != yo.id for pt in partes_nuevas):
        partes_nuevas = (*partes_nuevas, ParteEntrada(yo.id, Decimal(yo.peso), None, False))

    datos = replace(datos_base, partes=partes_nuevas, consumos=tuple(consumos_nuevos))
    from app.services.division import acciones

    return acciones.accion_editar_gasto(
        db, grupo, yo, gasto.id, gasto.version, datos, evento="consumos_marcados"
    )


def calcular_gasto(
    db: Session,
    grupo: GrupoDivision,
    quien: Optional[ParticipanteDivision],
    datos: DatosGasto,
    gasto_id: Optional[UUID] = None,
) -> dict[str, Any]:
    """Vista previa del reparto de un gasto sin escribir nada en la base."""
    personas = personas_del_grupo(db, grupo.id)
    nombres = {p.id: p.nombre for p in personas}
    gasto_actual: Optional[GastoDivision] = None
    permitidas_inactivas: set[UUID] = set()
    if gasto_id is not None:
        gasto_actual = gasto_del_grupo(db, grupo.id, gasto_id)
        turno = gasto_actual.turno
        _, permitidas_inactivas = foto_desde_db(db, gasto_actual, personas)
    else:
        turno = int(
            db.scalar(select(func.count(GastoDivision.id)).where(GastoDivision.grupo_id == grupo.id))
            or 0
        )

    moneda = datos.moneda if datos.moneda is not None else grupo.moneda
    total_q = Decimal(datos.total).quantize(CENTAVO)
    reparto = armar_reparto(
        personas,
        total_q,
        datos.modo,
        datos.pagadores,
        datos.partes,
        datos.consumos,
        datos.extras,
        turno=turno,
        permitidas_inactivas=permitidas_inactivas,
        sin_marcar_in=datos.sin_marcar,
    )
    partes_map = {pt.participante_id: pt.monto for pt in reparto.partes}
    quien_id = quien.id if quien is not None else None
    ajuste = ajustes.resolver_ajuste(
        datos.ajuste,
        quien_id,
        reparto.pagadores,
        partes_map,
        {p.id for p in personas},
        turno,
        gasto_actual=gasto_actual,
    )
    aj_partes = ajuste.partes if (ajuste is not None and ajuste.compartido) else {}
    partes_out = []
    for pt in reparto.partes:
        aj_val = Decimal(aj_partes.get(pt.participante_id, CERO)).quantize(CENTAVO)
        partes_out.append(
            {
                "participante_id": pt.participante_id,
                "nombre": nombres[pt.participante_id],
                "monto": pt.monto,
                "ajuste": aj_val,
                "queda": (pt.monto + aj_val).quantize(CENTAVO),
            }
        )

    sm = None
    if datos.modo == ModoReparto.ITEMS:
        consumos_motor = [Consumo(c.monto, c.consumen, c.unidades) for c in reparto.consumos]
        entre_ids = [pt.participante_id for pt in reparto.partes if pt.sin_marcar]
        sm = resumen_sin_marcar(consumos_motor, entre_ids, nombres, moneda)

    return {
        "total": total_q,
        "moneda": moneda,
        "diferencia": reparto.diferencia,
        "partes": partes_out,
        "sin_marcar": sm,
    }
