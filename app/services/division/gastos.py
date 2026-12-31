"""
Alta, edición, borrado y restauración de gastos de un grupo de división (7.14 D1).

Cada gasto guarda pagadores, partes (con su peso, valor, no_paga y monto del motor), items
(consumos primero y extras después) y consumos por item. Todas las escrituras hacen flush y
nunca commit; dejan su evento con la foto completa del gasto.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import delete, func, inspect as sa_inspect, select
from sqlalchemy.orm import Session

from app.core.catalogo_categorias import obtener_categoria, obtener_subcategoria
from app.core.division import ModoReparto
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
from app.models.usuario import Moneda
from app.services.division import ajustes as aj, aprobacion, errores
from app.services.division.acceso import gasto_del_grupo
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.services.division.fotos_gasto import foto_desde_armado, foto_desde_db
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
    sin_marcar: tuple[UUID, ...] = ()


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


def _guardar_hijos(
    db: Session, gasto_id: UUID, rep: RepartoArmado,
    reintegros: Optional[dict[UUID, Decimal]] = None,
    ajustes_partes: Optional[dict[UUID, Decimal]] = None,
    ids_consumos: Optional[dict[tuple[Optional[str], Decimal, Optional[int]], list[UUID]]] = None,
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
            sin_marcar=pt.sin_marcar,
        )
        for pt in rep.partes
    ])
    orden = 0
    for c in rep.consumos:
        clave = (c.descripcion, c.monto, c.unidades)
        libres = ids_consumos.get(clave) if ids_consumos else None
        datos_item: dict[str, Any] = dict(
            gasto_id=gasto_id, orden=orden, tipo=ITEM_CONSUMO,
            descripcion=c.descripcion, monto=c.monto, forma=ITEM_CONSUMO,
            unidades=c.unidades,
        )
        if libres:
            datos_item["id"] = libres.pop(0)
        item = ItemGastoDivision(**datos_item)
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
        datos.extras, turno=turno, sin_marcar_in=datos.sin_marcar,
    )
    ajuste = aj.resolver_ajuste(
        datos.ajuste, quien.id, reparto.pagadores,
        {pt.participante_id: pt.monto for pt in reparto.partes}, {p.id for p in personas}, turno,
    )
    estado, falta_aprobar = aprobacion.al_crear(grupo, quien)
    gasto = GastoDivision(
        grupo_id=grupo.id, descripcion=desc, categoria=cat, subcategoria=sub,
        fecha=fecha_gasto, moneda=moneda, total=total_q, modo=datos.modo.value,
        turno=turno, estado=estado, falta_aprobar=falta_aprobar, cargado_por_id=quien.id,
    )
    aj.aplicar_ajuste_a_gasto(gasto, ajuste)
    db.add(gasto)
    db.flush()
    _guardar_hijos(db, gasto.id, reparto, ajustes_partes=ajuste.partes if ajuste else None)
    foto = foto_desde_armado(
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
    gasto_id: UUID, version: int, datos: DatosGasto, *,
    evento: str = "gasto_cambiado",
) -> GastoDivision:
    """Reemplaza el gasto conservando id, turno, estado, cargado_por y fecha_creacion."""
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.GASTO_ELIMINADO, 409)
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)

    desc, cat, sub, fecha_gasto, moneda = _validar_comunes(grupo, datos)
    personas = personas_del_grupo(db, grupo.id)
    antes, permitidas_inactivas = foto_desde_db(db, gasto, personas)
    total_q = Decimal(datos.total).quantize(CENTAVO)

    reparto = armar_reparto(
        personas, total_q, datos.modo, datos.pagadores, datos.partes, datos.consumos,
        datos.extras, turno=gasto.turno, permitidas_inactivas=permitidas_inactivas,
        sin_marcar_in=datos.sin_marcar,
    )
    partes_map = {pt.participante_id: pt.monto for pt in reparto.partes}
    ajuste = aj.resolver_ajuste(
        datos.ajuste, quien.id, reparto.pagadores, partes_map, {p.id for p in personas},
        gasto.turno, gasto_actual=gasto,
    )
    despues = foto_desde_armado(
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
    claves_plata = ("total", "moneda", "pagadores", "partes", "ajuste")
    if any(antes.get(k) != despues.get(k) for k in claves_plata):
        aprobacion.al_cambiar_plata(grupo, quien, gasto)
    gasto.version += 1

    # Ids estables: un consumo igual (descripción, monto y unidades) conserva su id al editar.
    consumos_previos = db.execute(
        select(
            ItemGastoDivision.id,
            ItemGastoDivision.descripcion,
            ItemGastoDivision.monto,
            ItemGastoDivision.unidades,
        )
        .where(
            ItemGastoDivision.gasto_id == gasto.id,
            ItemGastoDivision.tipo == ITEM_CONSUMO,
        )
        .order_by(ItemGastoDivision.orden, ItemGastoDivision.id)
    ).all()
    ids_consumos: dict[tuple[Optional[str], Decimal, Optional[int]], list[UUID]] = {}
    ids_viejos: set[UUID] = set()
    for cid, cdesc, cmonto, cunidades in consumos_previos:
        ids_viejos.add(cid)
        ids_consumos.setdefault(
            (cdesc, Decimal(cmonto).quantize(CENTAVO), cunidades), []
        ).append(cid)
    if ids_viejos:
        for obj in list(db.identity_map.values()):
            if isinstance(obj, (ItemGastoDivision, ConsumoItemDivision)):
                ident = sa_inspect(obj).identity
                if ident and ident[0] in ids_viejos:
                    db.expunge(obj)

    item_ids = select(ItemGastoDivision.id).where(ItemGastoDivision.gasto_id == gasto.id)
    for modelo, cond in (
        (ConsumoItemDivision, ConsumoItemDivision.item_id.in_(item_ids)),
        (ItemGastoDivision, ItemGastoDivision.gasto_id == gasto.id),
        (ParteGastoDivision, ParteGastoDivision.gasto_id == gasto.id),
        (PagadorGastoDivision, PagadorGastoDivision.gasto_id == gasto.id),
    ):
        db.execute(delete(modelo).where(cond), execution_options={"synchronize_session": False})
    db.flush()
    _guardar_hijos(
        db, gasto.id, reparto, reintegros, ajuste.partes if ajuste else None,
        ids_consumos=ids_consumos,
    )
    anotar(db, grupo, quien, evento, "gasto", gasto.id, antes=antes, despues=despues)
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
    antes, _ = foto_desde_db(db, gasto, personas_del_grupo(db, grupo.id))
    gasto.borrado_en = datetime.now(timezone.utc)
    gasto.borrado_por_id = quien.id
    aprobacion.al_eliminar(quien, gasto)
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
    aprobacion.al_restaurar(grupo, quien, gasto)
    gasto.version += 1
    db.flush()
    despues, _ = foto_desde_db(db, gasto, personas_del_grupo(db, grupo.id))
    anotar(db, grupo, quien, "gasto_restaurado", "gasto", gasto.id, despues=despues)
    return gasto
