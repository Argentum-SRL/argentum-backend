# -*- coding: utf-8 -*-
"""
app/services/analisis_comercios_service.py

Desglose de gastos por comercio para el módulo de Análisis.
Reutiliza la regla de clave de comercio de memoria_comercio_service.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.transaccion import Transaccion
from app.services.analisis_ciclos_service import (
    aplicar_filtros_extra,
    convertir_movimiento,
    obtener_mapa_cotizaciones,
)
from app.services.definiciones_service import condicion_gasto
from app.services.memoria_comercio_service import clave_comercio
from app.utils.formato import formatear_monto

CERO = Decimal("0")
CIEN = Decimal("100")

_RE_CUOTA_SOLA = re.compile(
    r"^\s*cuota\s+\d+\s*/\s*\d+\s*$",
    re.IGNORECASE,
)
_RE_SUFIJO_CUOTA = re.compile(
    r"\s*\(\s*cuota\s+\d+\s*/\s*\d+\s*\)\s*$",
    re.IGNORECASE,
)
_RE_PREFIJO_PREPAGO = re.compile(
    r"^\s*prepago\s+de\s+\d+\s+cuotas\s+restantes:\s*",
    re.IGNORECASE,
)


def limpiar_descripcion(descripcion: Optional[str]) -> Optional[str]:
    """Limpia sufijos de cuota y prefijos de prepago de una descripción."""
    if descripcion is None:
        return None
    texto = descripcion.strip()
    if not texto:
        return None
    if _RE_CUOTA_SOLA.match(texto):
        return None
    texto = _RE_SUFIJO_CUOTA.sub("", texto).strip()
    texto = _RE_PREFIJO_PREPAGO.sub("", texto).strip()
    if not texto or _RE_CUOTA_SOLA.match(texto):
        return None
    return texto


def clave_y_nombre(descripcion: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Devuelve (clave, nombre_limpio); si no hay clave, ambos son None."""
    limpia = limpiar_descripcion(descripcion)
    clave = clave_comercio(limpia) if limpia is not None else None
    if clave is None:
        return None, None
    return clave, limpia


def _formatear_monto_detalle(monto: Decimal, moneda: str) -> str:
    """Formatea un monto redondeado (entero en pesos, 2 decimales en dólares)."""
    mon = moneda.upper()
    if mon == "USD":
        red = monto.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        red = monto.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return formatear_monto(red, mon)


def texto_detalle_comercio(
    gasto_actual: Decimal | int | float,
    gasto_anterior: Decimal | int | float,
    moneda: str,
) -> Optional[str]:
    """Arma el texto comparativo de este ciclo contra la misma altura del anterior."""
    u_dec = Decimal(str(gasto_actual))
    p_dec = Decimal(str(gasto_anterior))
    if u_dec == CERO and p_dec == CERO:
        return None
    if p_dec == CERO:
        m_u = _formatear_monto_detalle(u_dec, moneda)
        return f"Este ciclo: {m_u}. A esta altura del anterior, nada."
    if u_dec == CERO:
        m_p = _formatear_monto_detalle(p_dec, moneda)
        return f"Este ciclo, nada. A esta altura del anterior: {m_p}."
    dif = abs(u_dec - p_dec)
    m_dif = _formatear_monto_detalle(dif, moneda)
    if m_dif == _formatear_monto_detalle(CERO, moneda):
        return "Este ciclo: lo mismo que a esta altura del anterior."
    if u_dec > p_dec:
        return f"Este ciclo: {m_dif} más que a esta altura del anterior."
    return f"Este ciclo: {m_dif} menos que a esta altura del anterior."


def _elegir_nombre_grupo(nombres_stats: Dict[str, Dict[str, Any]]) -> str:
    """Elige el nombre más repetido; empata por fecha más reciente y orden alfabético."""
    return min(
        nombres_stats.items(),
        key=lambda kv: (
            -kv[1]["count"],
            -kv[1]["max_fecha"].toordinal(),
            kv[0],
        ),
    )[0]


def _sumar_por_clave(
    db: Session,
    cond_gasto: Any,
    modo: str,
    ref_hoy: date,
    ipc_hoy: Optional[Dict[str, Decimal]] = None,
) -> Dict[Optional[str], Decimal]:
    """Suma el gasto convertido por clave de comercio para una condición de filtro."""
    rows = db.execute(
        select(
            Transaccion.fecha,
            Transaccion.moneda,
            Transaccion.descripcion,
            Transaccion.monto,
        ).where(cond_gasto)
    ).all()
    if not rows:
        return {}
    fechas = {r[0] for r in rows}
    cots = obtener_mapa_cotizaciones(db, modo, fechas)
    acum: Dict[Optional[str], Decimal] = {}
    for f_tx, mon_tx, desc_tx, monto_tx in rows:
        m_code = mon_tx.value if hasattr(mon_tx, "value") else str(mon_tx)
        m_conv, _ = convertir_movimiento(
            Decimal(str(monto_tx)),
            m_code,
            f_tx,
            modo,
            cots,
            ipc_hoy=ipc_hoy,
            ref_hoy=ref_hoy,
        )
        if m_conv is None:
            continue
        clave, _ = clave_y_nombre(desc_tx)
        acum[clave] = acum.get(clave, CERO) + m_conv
    return acum


def _calcular_mapas_ciclo_actual_y_anterior(
    db: Session,
    usuario_id: UUID,
    ciclos_con_prev: List[Dict[str, Any]],
    ref_hoy: date,
    modo: str,
    billetera_id: Optional[UUID],
    tarjeta_id: Optional[UUID],
    categoria_id: Optional[UUID],
    naturaleza: Optional[str],
    ipc_hoy: Optional[Dict[str, Decimal]],
) -> tuple[Dict[Optional[str], Decimal], Dict[Optional[str], Decimal]]:
    """Calcula el gasto por comercio en el ciclo en curso (U) y el anterior a igual altura (P)."""
    u_map: Dict[Optional[str], Decimal] = {}
    p_map: Dict[Optional[str], Decimal] = {}
    if not ciclos_con_prev:
        return u_map, p_map

    ciclo_act = ciclos_con_prev[-1]
    u_ini: date = ciclo_act["fecha_inicio"]
    u_fin: date = min(ciclo_act["fecha_fin"], ref_hoy)
    if u_ini > ref_hoy:
        return u_map, p_map

    cond_u = aplicar_filtros_extra(
        condicion_gasto(usuario_id, desde=u_ini, hasta=u_fin, hoy=ref_hoy),
        billetera_id=billetera_id,
        tarjeta_id=tarjeta_id,
        categoria_id=categoria_id,
        naturaleza=naturaleza,
    )
    u_map = _sumar_por_clave(db, cond_u, modo, ref_hoy, ipc_hoy=ipc_hoy)

    if len(ciclos_con_prev) >= 2:
        ciclo_ant = ciclos_con_prev[-2]
        dias_delta = max(0, (ref_hoy - u_ini).days)
        p_ini: date = ciclo_ant["fecha_inicio"]
        p_fin: date = min(
            p_ini + timedelta(days=dias_delta),
            ciclo_ant["fecha_fin"],
        )
        cond_p = aplicar_filtros_extra(
            condicion_gasto(
                usuario_id,
                desde=p_ini,
                hasta=p_fin,
                hoy=ref_hoy,
            ),
            billetera_id=billetera_id,
            tarjeta_id=tarjeta_id,
            categoria_id=categoria_id,
            naturaleza=naturaleza,
        )
        p_map = _sumar_por_clave(db, cond_p, modo, ref_hoy, ipc_hoy=ipc_hoy)

    return u_map, p_map


def desglose_comercios(
    db: Session,
    usuario_id: UUID,
    cond_gasto: Any,
    modo: str,
    moneda_visual: str,
    ciclos_con_prev: List[Dict[str, Any]],
    ref_hoy: date,
    billetera_id: Optional[UUID] = None,
    tarjeta_id: Optional[UUID] = None,
    categoria_id: Optional[UUID] = None,
    naturaleza: Optional[str] = None,
    ipc_hoy: Optional[Dict[str, Decimal]] = None,
) -> List[Dict[str, Any]]:
    """Calcula el desglose de gastos agrupado por comercio con detalle del ciclo actual."""
    rows = db.execute(
        select(
            Transaccion.fecha,
            Transaccion.moneda,
            Transaccion.descripcion,
            Transaccion.monto,
        ).where(cond_gasto)
    ).all()
    if not rows:
        return []

    fechas = {r[0] for r in rows}
    cots = obtener_mapa_cotizaciones(db, modo, fechas)

    grupos_acum: Dict[Optional[str], Dict[str, Any]] = {}
    for f_tx, mon_tx, desc_tx, monto_tx in rows:
        m_code = mon_tx.value if hasattr(mon_tx, "value") else str(mon_tx)
        m_conv, _ = convertir_movimiento(
            Decimal(str(monto_tx)),
            m_code,
            f_tx,
            modo,
            cots,
            ipc_hoy=ipc_hoy,
            ref_hoy=ref_hoy,
        )
        if m_conv is None:
            continue
        clave, limpia = clave_y_nombre(desc_tx)
        if clave not in grupos_acum:
            grupos_acum[clave] = {
                "clave": clave,
                "monto": CERO,
                "cantidad_movimientos": 0,
                "nombres": {},
            }
        entry = grupos_acum[clave]
        entry["monto"] += m_conv
        entry["cantidad_movimientos"] += 1
        if clave is not None and limpia is not None:
            nombres_map = entry["nombres"]
            if limpia not in nombres_map:
                nombres_map[limpia] = {
                    "count": 1,
                    "max_fecha": f_tx,
                }
            else:
                nombres_map[limpia]["count"] += 1
                if f_tx > nombres_map[limpia]["max_fecha"]:
                    nombres_map[limpia]["max_fecha"] = f_tx

    grupos_validos: List[Dict[str, Any]] = []
    for entry in grupos_acum.values():
        if entry["monto"] <= CERO:
            continue
        nombre = (
            "Sin descripción"
            if entry["clave"] is None
            else _elegir_nombre_grupo(entry["nombres"])
        )
        grupos_validos.append({
            "clave": entry["clave"],
            "nombre": nombre,
            "monto": entry["monto"],
            "cantidad_movimientos": entry["cantidad_movimientos"],
            "es_otros": False,
        })

    if not grupos_validos:
        return []

    grupos_validos.sort(key=lambda g: (-g["monto"], g["nombre"]))
    suma_total = sum((g["monto"] for g in grupos_validos), CERO)

    if len(grupos_validos) > 10:
        restantes = grupos_validos[9:]
        renglones = grupos_validos[:9] + [{
            "clave": None,
            "nombre": f"Otros {len(restantes)} comercios",
            "monto": sum((r["monto"] for r in restantes), CERO),
            "cantidad_movimientos": sum(
                r["cantidad_movimientos"] for r in restantes
            ),
            "es_otros": True,
        }]
    else:
        renglones = grupos_validos

    u_map, p_map = _calcular_mapas_ciclo_actual_y_anterior(
        db,
        usuario_id,
        ciclos_con_prev,
        ref_hoy,
        modo,
        billetera_id,
        tarjeta_id,
        categoria_id,
        naturaleza,
        ipc_hoy,
    )

    max_monto = max((r["monto"] for r in renglones), default=CERO)
    resultado: List[Dict[str, Any]] = []
    for item in renglones:
        monto_dec: Decimal = item["monto"]
        pct_total = (
            round(float((monto_dec / suma_total) * CIEN), 1)
            if suma_total > CERO
            else 0.0
        )
        ancho_barra = (
            round(float((monto_dec / max_monto) * CIEN), 1)
            if max_monto > CERO
            else 0.0
        )
        detalle = (
            None
            if item["es_otros"]
            else texto_detalle_comercio(
                u_map.get(item["clave"], CERO),
                p_map.get(item["clave"], CERO),
                moneda_visual,
            )
        )
        resultado.append({
            "clave": item["clave"],
            "nombre": item["nombre"],
            "monto": round(float(monto_dec), 2),
            "porcentaje_del_total": pct_total,
            "ancho_barra_pct": ancho_barra,
            "cantidad_movimientos": item["cantidad_movimientos"],
            "detalle": detalle,
        })

    return resultado
