# -*- coding: utf-8 -*-
"""
app/services/gasto_filas.py
Lecturas compartidas de filas de gasto, ciclos cerrados e IPC.
Solo lectura: sin commit, flush ni llamadas de red.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.categoria import Categoria
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.tools import IPCCache
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.services.consejos_reglas import (
    FilaGasto,
    GrupoHormiga,
    grupos_hormiga,
    tickets_90,
)
from app.services.dashboard_service import get_ciclo_fechas
from app.services.definiciones_service import (
    Naturaleza,
    condicion_gasto,
    es_espejo,
    naturaleza,
)
from app.utils.finanzas import _indice_por_mes


def indices_ipc(db: Session) -> dict[str, Decimal]:
    """Carga los índices IPC de la base ordenados por fecha."""
    ipc_filas = db.query(IPCCache).order_by(IPCCache.fecha_dato).all()
    return _indice_por_mes(ipc_filas)


def ciclos_cerrados(
    usuario: Usuario,
    inicio_actual: date,
    min_fecha: date,
    hasta: int = 6,
) -> list[tuple[date, date]]:
    """
    Obtiene los ciclos cerrados hacia atrás a partir del ciclo actual,
    del más nuevo al más viejo, solo mientras inicio >= min_fecha.
    """
    cerrados: list[tuple[date, date]] = []
    fin_k = inicio_actual - timedelta(days=1)
    for _ in range(hasta):
        inicio_k, fin_k_calc = get_ciclo_fechas(usuario, fin_k)
        if inicio_k < min_fecha:
            break
        cerrados.append((inicio_k, fin_k_calc))
        fin_k = inicio_k - timedelta(days=1)
    return cerrados


def filas_gasto(
    db: Session,
    usuario_id: UUID,
    desde: date,
    hasta: date,
    hoy: date,
) -> list[FilaGasto]:
    """
    Consulta en una única query las filas de gasto del usuario con su categoría y subcategoría.
    """
    cond_g = condicion_gasto(
        usuario_id,
        desde=desde,
        hasta=hasta,
        moneda=None,
        hoy=hoy,
    )
    txs_query = (
        db.query(
            Transaccion,
            Categoria.nombre,
            Subcategoria.nombre,
            GrupoCuotas.cantidad_cuotas,
        )
        .outerjoin(Categoria, Transaccion.categoria_id == Categoria.id)
        .outerjoin(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
        .outerjoin(GrupoCuotas, Transaccion.grupo_cuotas_id == GrupoCuotas.id)
        .filter(cond_g)
        .all()
    )

    filas: list[FilaGasto] = []
    for tx, cat_nombre, subcat_nombre, cant_cuotas in txs_query:
        moneda_tx = (
            tx.moneda.value
            if hasattr(tx.moneda, "value")
            else str(tx.moneda)
        ) if tx.moneda else "ARS"
        filas.append(
            FilaGasto(
                fecha=tx.fecha,
                monto=Decimal(str(tx.monto)),
                moneda=moneda_tx,
                categoria=cat_nombre,
                subcategoria=subcat_nombre,
                es_espejo=es_espejo(tx),
                es_cuota=(
                    naturaleza(tx) is Naturaleza.CUOTA_HIJA and (cant_cuotas or 0) > 1
                ),
            )
        )

    return filas


def hormiga_del_ciclo(
    db: Session,
    usuario_id: Any,
    desde: date,
    hasta: date,
    moneda: str,
    hoy: date,
) -> list[GrupoHormiga]:
    """
    Lectura compartida de gastos hormiga en un ciclo según las reglas de C1.
    Solo lectura.
    """
    desde_90 = min(desde, hasta - timedelta(days=89))
    filas = filas_gasto(db, usuario_id, desde_90, hasta, hoy)
    filas_ciclo = [f for f in filas if desde <= f.fecha <= hasta]
    return grupos_hormiga(filas_ciclo, tickets_90(filas, moneda, hasta), moneda)


