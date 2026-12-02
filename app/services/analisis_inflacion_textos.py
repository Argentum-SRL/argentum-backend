# -*- coding: utf-8 -*-
"""
app/services/analisis_inflacion_textos.py

Funciones puras para textos de pesos de hoy e inflación en Análisis.
Sin acceso a la base de datos ni a la fecha del sistema.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Dict, Optional

from app.services.perfil_financiero_textos import entero, mes_txt

CERO = Decimal("0")
UNO = Decimal("1")
CIEN = Decimal("100")


def nota_inflacion(ultimo_mes: str, hoy: date) -> str:
    """Arma la nota con el último mes de datos del INDEC."""
    return f"Con datos del INDEC hasta {mes_txt(ultimo_mes, hoy)}."


def armar_pesos_de_hoy(
    moneda_visual: str,
    ipc: Dict[str, Decimal],
    pesos_de_hoy: bool,
    hoy: date,
) -> Dict[str, Any]:
    """Arma el bloque 'pesos_de_hoy' para resumen y comparativa."""
    disponible = moneda_visual == "ARS" and bool(ipc)
    aplicado = bool(pesos_de_hoy) and disponible
    texto: Optional[str] = None
    if aplicado:
        ultimo_mes = max(ipc)
        texto = f"Montos en pesos de hoy. {nota_inflacion(ultimo_mes, hoy)}"
    return {
        "disponible": disponible,
        "aplicado": aplicado,
        "texto": texto,
    }


def frase_inflacion_comparativa(
    gasto_a_hoy: Decimal,
    gasto_b_hoy: Decimal,
    parcial: bool,
) -> Optional[str]:
    """Arma la frase fija descontando la inflación para Comparar dos ciclos."""
    if gasto_b_hoy <= CERO or gasto_a_hoy <= CERO:
        return None
    cambio = gasto_a_hoy / gasto_b_hoy - UNO
    porcentaje = int(entero(abs(cambio) * CIEN))
    if parcial:
        prefijo = "A esta altura del ciclo, descontando la inflación, "
    else:
        prefijo = "Descontando la inflación, "
    if porcentaje == 0:
        return f"{prefijo}gastaste lo mismo."
    if cambio > CERO:
        return f"{prefijo}gastaste un {porcentaje}% más."
    return f"{prefijo}gastaste un {porcentaje}% menos."


def armar_bloque_inflacion(
    gasto_a_hoy: Decimal,
    gasto_b_hoy: Decimal,
    parcial: bool,
    ultimo_mes: str,
    hoy: date,
) -> Optional[Dict[str, str]]:
    """Arma el diccionario 'inflacion' con frase y nota, o None si no aplica."""
    frase = frase_inflacion_comparativa(gasto_a_hoy, gasto_b_hoy, parcial)
    if frase is None:
        return None
    return {
        "frase": frase,
        "nota": nota_inflacion(ultimo_mes, hoy),
    }
