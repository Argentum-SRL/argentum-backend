# -*- coding: utf-8 -*-
"""
Reglas de los datos de una cuenta que valen igual en la web y en WhatsApp (VD, validaciones
completas del bloque de varias cuentas). El servidor es la fuente de verdad; la web repite
estas reglas solo para avisar antes de mandar.

- Tasa por año (TNA) de una cuenta o un plazo fijo: entre 0% y 1.000%. Es el mismo tope que
  ya usaba la web al cargar la tasa; la tasa de una compra en cuotas tiene su propio tope (3.000%).
- Tope de la tasa (lo máximo que rinde la cuenta): si se carga, tiene que ser mayor a 0.
"""
from __future__ import annotations

from decimal import Decimal

from fastapi import HTTPException

TASA_MAXIMA = Decimal("1000")

TEXTO_TASA_FUERA_DE_RANGO = "La tasa tiene que ser entre 0% y 1.000% por año."
TEXTO_TOPE_CERO = "El tope de la tasa tiene que ser mayor a 0."


def validar_tasa(tna: Decimal | int | float | str | None) -> None:
    """400 si la tasa por año de una cuenta no está entre 0% y 1.000% (sin tasa no se controla)."""
    if tna is None:
        return
    valor = Decimal(str(tna))
    if valor < Decimal("0") or valor > TASA_MAXIMA:
        raise HTTPException(status_code=400, detail=TEXTO_TASA_FUERA_DE_RANGO)


def validar_tope(tope: Decimal | int | float | str | None) -> None:
    """400 si el tope de la tasa vino en 0 (sin tope no se controla)."""
    if tope is None:
        return
    if Decimal(str(tope)) <= Decimal("0"):
        raise HTTPException(status_code=400, detail=TEXTO_TOPE_CERO)
