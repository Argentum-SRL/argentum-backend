"""
La categoría y el presupuesto de lo anotado por un gasto de división en las cuentas de una persona
(7.14 D2).

Es la del gasto, salvo que esa persona haya elegido otra a mano en sus movimientos. Al deshacer lo
anotado, la elegida se guarda en datos_pago["categorias"] para ponerla de nuevo al rehacerlo:
{"compra": [categoría, subcategoría], "otro": None}, donde "otro" es "Pagó otro" y None es la del
gasto. Si además eligió un presupuesto, o que no cuente en ninguno, van al final de esa lista:
[categoría o None, subcategoría, presupuesto, no contar]. Solo se guarda si algo fue elegido.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.categoria import Categoria, EstadoCategoria
from app.models.division import AnotacionDivision, GastoDivision
from app.models.presupuesto import Presupuesto
from app.models.subcategoria import EstadoSubcategoria, Subcategoria
from app.models.transaccion import TipoTransaccion, Transaccion
from app.services.definiciones_service import cond_sin_cuota_hija, es_espejo
from app.services.division.anotar_cuentas import categoria_egreso_por_nombre

Elegidas = dict[str, Optional[list[Any]]]
Par = tuple[Optional[UUID], Optional[UUID]]


def _filas(db: Session, anot: AnotacionDivision) -> dict[str, Transaccion]:
    """La compra que creó el grupo y "Pagó otro", las que existan."""
    filas: dict[str, Transaccion] = {}
    if anot.transaccion_creada and anot.transaccion_id is not None:
        compra = db.get(Transaccion, anot.transaccion_id)
        if compra is not None:
            filas["compra"] = compra
    de_mas = (anot.datos_pago or {}).get("reintegro_de_mas", [])
    for tx in db.scalars(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == anot.id,
            Transaccion.tipo == TipoTransaccion.EGRESO,
            Transaccion.rol_deuda.is_(None),
            cond_sin_cuota_hija(),
        )
    ).all():
        if tx.id != anot.transaccion_id and not es_espejo(tx) and str(tx.id) not in de_mas:
            filas["otro"] = tx
    return filas


def categorias_elegidas(
    db: Session, anot: AnotacionDivision, gasto: GastoDivision,
    antes: Optional[tuple[Optional[str], Optional[str]]] = None,
) -> Elegidas:
    """Qué eligió a mano en cada fila; `antes` es la categoría que tenía el gasto al anotarse."""
    nombres = antes if antes is not None else (gasto.categoria, gasto.subcategoria)
    del_gasto = categoria_egreso_por_nombre(db, *nombres)
    elegidas: Elegidas = dict((anot.datos_pago or {}).get("categorias") or {})
    for clave, tx in _filas(db, anot).items():
        propia = tx.categoria_id is not None and (tx.categoria_id, tx.subcategoria_id) != del_gasto
        elegida: list[Any] = [None, None]
        if propia:
            elegida = [str(tx.categoria_id), str(tx.subcategoria_id) if tx.subcategoria_id else None]
        if tx.presupuesto_id is not None or tx.excluir_presupuestos:
            presupuesto = str(tx.presupuesto_id) if tx.presupuesto_id else None
            elegida += [presupuesto, bool(tx.excluir_presupuestos)]
        elegidas[clave] = elegida if elegida != [None, None] else None
    return elegidas


def guardar_elegidas(anot: AnotacionDivision, elegidas: Elegidas) -> None:
    """Las deja en datos_pago, o las saca si ninguna fue elegida."""
    datos = {k: v for k, v in (anot.datos_pago or {}).items() if k != "categorias"}
    if any(elegidas.values()):
        datos["categorias"] = elegidas
    anot.datos_pago = datos or None


def _resolver(db: Session, elegidas: Elegidas, claves: tuple[str, str], gasto: GastoDivision) -> Par:
    """La primera de esas filas que existía; la del gasto si no eligió otra o ya no está activa."""
    par = next((elegidas[c] for c in claves if c in elegidas), None)
    if par is not None and par[0]:
        cat = db.get(Categoria, UUID(par[0]))
        sub = db.get(Subcategoria, UUID(par[1])) if par[1] else None
        if cat is not None and cat.estado == EstadoCategoria.ACTIVA:
            sirve = sub is not None and sub.estado == EstadoSubcategoria.ACTIVA
            return cat.id, sub.id if sirve else None
    return categoria_egreso_por_nombre(db, gasto.categoria, gasto.subcategoria)


def _presupuesto(
    db: Session, usuario_id: UUID, elegidas: Elegidas, claves: tuple[str, str]
) -> tuple[Optional[UUID], bool]:
    """El presupuesto elegido a mano (si sigue activo) y si pidió que no cuente en ninguno."""
    par = next((elegidas[c] for c in claves if c in elegidas), None)
    if par is None or len(par) < 4:
        return None, False
    presupuesto = db.get(Presupuesto, UUID(par[2])) if par[2] else None
    sirve = (
        presupuesto is not None
        and presupuesto.usuario_id == usuario_id
        and presupuesto.eliminado_en is None
    )
    return presupuesto.id if sirve else None, bool(par[3])


def presupuesto_de_compra(
    db: Session, usuario_id: UUID, elegidas: Elegidas
) -> tuple[Optional[UUID], bool]:
    return _presupuesto(db, usuario_id, elegidas, ("compra", "otro"))


def presupuesto_de_otro(
    db: Session, usuario_id: UUID, elegidas: dict[int, Elegidas]
) -> tuple[Optional[UUID], bool]:
    con_otro = next((e for _, e in sorted(elegidas.items()) if "otro" in e), None)
    return _presupuesto(db, usuario_id, con_otro or elegidas.get(0, {}), ("otro", "compra"))


def categoria_de_compra(db: Session, elegidas: Elegidas, gasto: GastoDivision) -> Par:
    return _resolver(db, elegidas, ("compra", "otro"), gasto)


def categoria_de_otro(db: Session, elegidas: dict[int, Elegidas], gasto: GastoDivision) -> Par:
    """La de "Pagó otro", esté en el medio que esté; si no había, la de la primera compra."""
    con_otro = next((e for _, e in sorted(elegidas.items()) if "otro" in e), None)
    return _resolver(db, con_otro or elegidas.get(0, {}), ("otro", "compra"), gasto)
