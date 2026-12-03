# -*- coding: utf-8 -*-
"""
app/services/liquidez_cuentas.py — Clasificación de liquidez de cuentas y entrada de plazos fijos.

Funciones puras con Decimal, sin acceso a base de datos, red ni fecha del sistema.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.core.entidades import ENTIDADES, entidad_de_billetera
from app.models.billetera import ModalidadPlazoFijo
from app.services.definiciones_service import es_billetera_de_inversion
from app.services.plazo_fijo_service import cobro_tradicional, es_plazo_fijo

CERO = Decimal("0")


def _es_pesos(b: Any) -> bool:
    """Indica si la cuenta está en pesos (sin atributo moneda o None cuenta como pesos)."""
    moneda_raw = getattr(b, "moneda", None)
    if moneda_raw is None:
        return True
    moneda_val = (
        moneda_raw.value if hasattr(moneda_raw, "value") else str(moneda_raw)
    )
    return moneda_val.strip().upper() == "ARS"


def _es_fondo_rescate_en_el_dia(b: Any) -> bool:
    """Indica si una cuenta en pesos usa una opción de catálogo de fondo money market."""
    if not _es_pesos(b):
        return False
    ent_id = entidad_de_billetera(b)
    if not ent_id or ent_id not in ENTIDADES:
        return False
    fuente_info = ENTIDADES[ent_id].get("fuente")
    if not isinstance(fuente_info, dict):
        return False
    opciones = fuente_info.get("opciones", [])
    claves_validas = [opt["clave"] for opt in opciones]
    nivel = getattr(b, "nivel_tasa", None)
    clave = nivel if (nivel and nivel in claves_validas) else fuente_info.get("base")
    if not clave:
        return False
    opt_elegida = next((o for o in opciones if o["clave"] == clave), None)
    return bool(opt_elegida and opt_elegida.get("fuente") == "argentinadatos_fci")


def clase_liquidez(b: Any) -> str:
    """
    Clasifica la liquidez de una cuenta para 'Si un mes no entrara plata':
    - 'al_instante': cuentas no de inversión (día a día y apartados) o inversiones en pesos
      en fondos de mercado de dinero con rescate en el día (fuente 'argentinadatos_fci').
    - 'plazo_fijo': cuentas de plazo fijo.
    - 'aparte': el resto de las cuentas de inversión.
    """
    if not es_billetera_de_inversion(b):
        return "al_instante"
    if es_plazo_fijo(b):
        return "plazo_fijo"
    if _es_fondo_rescate_en_el_dia(b):
        return "al_instante"
    return "aparte"


def entrada_plazo_fijo(b: Any, hoy: date) -> tuple[int, Decimal]:
    """
    Devuelve (dias_al_vencimiento, monto_seguro) para un plazo fijo respecto de hoy.
    En tradicional usa el cobro exacto al vencimiento; en UVA cuenta solo el capital
    para no estimar inflación.
    """
    vencimiento = b.pf_fecha_vencimiento
    constitucion = b.pf_fecha_constitucion
    dias = max(0, (vencimiento - hoy).days)

    mod_raw = getattr(b, "pf_modalidad", None)
    modalidad = (
        mod_raw.value if hasattr(mod_raw, "value") else str(mod_raw or "")
    ).lower()
    if modalidad == ModalidadPlazoFijo.UVA.value:
        return dias, Decimal(str(b.pf_monto))

    tna = b.tna if getattr(b, "tna", None) is not None else CERO
    resultado = cobro_tradicional(b.pf_monto, tna, constitucion, vencimiento)
    return dias, resultado.total
