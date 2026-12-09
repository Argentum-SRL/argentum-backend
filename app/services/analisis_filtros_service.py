# -*- coding: utf-8 -*-
"""
app/services/analisis_filtros_service.py

Consulta de billeteras activas y tarjetas disponibles para los filtros de Análisis.
Extraído de analisis_resumen_service.py para respetar el tope de 600 líneas.
"""
from __future__ import annotations

from typing import Any, Dict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.tarjeta_credito import TarjetaCredito
from app.services.analisis_insights_service import armar_frase_resumen, armar_insights
from app.services.analisis_peso_service import resolver_textos_auxiliares
from app.services.definiciones_service import cond_billetera_operativa


def obtener_filtros_disponibles(db: Session, usuario_id: UUID) -> Dict[str, Any]:
    """Devuelve las billeteras activas no de inversión y tarjetas del usuario."""
    billeteras_activas = (
        db.execute(
            select(Billetera)
            .where(
                Billetera.usuario_id == usuario_id,
                Billetera.estado == EstadoBilletera.ACTIVA,
                cond_billetera_operativa(),
            )
            .order_by(Billetera.es_principal.desc(), Billetera.nombre.asc())
        )
        .scalars()
        .all()
    )
    tarjetas_usuario = (
        db.execute(
            select(TarjetaCredito)
            .where(TarjetaCredito.usuario_id == usuario_id)
            .order_by(TarjetaCredito.nombre.asc())
        )
        .scalars()
        .all()
    )
    return {
        "billeteras": [
            {
                "id": str(b.id),
                "nombre": b.nombre_visible,
                "moneda": (
                    b.moneda.value
                    if hasattr(b.moneda, "value")
                    else str(b.moneda)
                ),
            }
            for b in billeteras_activas
        ],
        "tarjetas": [
            {
                "id": str(t.id),
                "nombre": t.nombre,
                "red": t.red.value if hasattr(t.red, "value") else str(t.red),
                "ultimos_4": t.apodo or (
                    t.red.value.upper()
                    if hasattr(t.red, "value")
                    else str(t.red).upper()
                ),
            }
            for t in tarjetas_usuario
        ],
    }


def armar_respuesta_resumen(
    modo: str,
    moneda_visual: str,
    pesos_info: Dict[str, Any],
    movs_sin_cot: int,
    solo_gastos: bool,
    ciclos: list[Dict[str, Any]],
    fecha_inicio_global: Any,
    fecha_fin_global: Any,
    alcance: str,
    suma_gastos_kpi: float,
    suma_ingresos_kpi: float | None,
    balance_kpi: float | None,
    tasa_ventana: float | None,
    prom_gasto: float,
    prom_ingreso: float | None,
    var_gasto: float | None,
    var_ingreso: float | None,
    var_texto: str | None,
    cant_ops: int,
    es_ult_en_curso: bool,
    ciclos_comp: int,
    gasto_total_referencia: float | None,
    peso_sobre_gasto_total_pct: float | None,
    serie_ciclos: list[Dict[str, Any]],
    desglose: list[Dict[str, Any]],
    comercios: list[Dict[str, Any]],
    totales_terminados: Dict[str, Any],
    total_desglose: Dict[str, Any],
    filtros: Dict[str, Any],
) -> Dict[str, Any]:
    """Arma narrativa, KPIs y diccionario final para obtener_resumen_analisis."""
    frase_resumen = armar_frase_resumen(
        solo_gastos=solo_gastos,
        alcance=alcance,
        es_ult_en_curso=es_ult_en_curso,
        dias_transcurridos=ciclos[-1]["dias_transcurridos"],
        dias_totales=ciclos[-1]["dias_totales"],
        variacion_gasto_vs_anterior_pct=var_gasto,
    )
    insights = armar_insights(
        desglose_categorias=desglose,
        variacion_gasto_vs_ant=var_gasto,
        es_ult_en_curso=es_ult_en_curso,
        ciclos_completos=ciclos_comp,
        tasa_ahorro_ventana=tasa_ventana,
        modo=modo,
        solo_gastos=solo_gastos,
    )
    aviso_cotizacion, tasa_ahorro_texto = resolver_textos_auxiliares(
        modo=modo,
        movs_sin_cot=movs_sin_cot,
        solo_gastos=solo_gastos,
        cant_ciclos=len(ciclos),
        tasa_ventana=tasa_ventana,
        es_ult_en_curso=es_ult_en_curso,
    )
    kpis_out = {
        "ingresos_totales": (
            round(suma_ingresos_kpi, 2) if suma_ingresos_kpi is not None else None
        ),
        "gastos_totales": round(suma_gastos_kpi, 2),
        "balance_neto": balance_kpi,
        "tasa_ahorro_pct": tasa_ventana,
        "tasa_ahorro_texto": tasa_ahorro_texto,
        "promedio_gasto_ciclo": prom_gasto,
        "promedio_ingreso_ciclo": prom_ingreso,
        "variacion_gasto_vs_anterior_pct": var_gasto,
        "variacion_ingreso_vs_anterior_pct": var_ingreso,
        "variacion_texto": var_texto,
        "cantidad_operaciones": cant_ops,
        "alcance": alcance,
        "frase_resumen": frase_resumen,
        "solo_gastos": solo_gastos,
        "gasto_total_referencia": gasto_total_referencia,
        "peso_sobre_gasto_total_pct": peso_sobre_gasto_total_pct,
    }
    if len(ciclos) == 1:
        etiqueta_periodo = f"Ciclo actual ({ciclos[-1]['rango_texto']})"
    else:
        etiqueta_periodo = (
            f"Últimos {len(ciclos)} ciclos "
            f"({ciclos[0]['etiqueta']} — {ciclos[-1]['etiqueta']})"
        )
    return {
        "moneda_modo": modo,
        "moneda_visual": moneda_visual,
        "pesos_de_hoy": pesos_info,
        "movimientos_sin_cotizacion": movs_sin_cot,
        "aviso_cotizacion": aviso_cotizacion,
        "cotizacion_referencia": {
            "texto": (
                "Pasamos cada movimiento con el dólar oficial "
                "del día en que se hizo."
            ),
        },
        "periodo_seleccionado": {
            "cantidad_ciclos": len(ciclos),
            "fecha_inicio": fecha_inicio_global.isoformat(),
            "fecha_fin": fecha_fin_global.isoformat(),
            "etiqueta": etiqueta_periodo,
        },
        "kpis": kpis_out,
        "insights": insights,
        "serie_ciclos": serie_ciclos,
        "desglose_categorias": desglose,
        "desglose_comercios": comercios,
        "totales_terminados": totales_terminados,
        "total_desglose": total_desglose,
        "filtros_disponibles": filtros,
    }
