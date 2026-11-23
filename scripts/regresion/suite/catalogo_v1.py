# -*- coding: utf-8 -*-
"""
scripts/regresion/suite/catalogo_v1.py

Entradas de catálogo para los escenarios V1.1 a V1.4 de la suite de WhatsApp.
"""
from __future__ import annotations

from typing import Any

from scripts.regresion.suite.escenarios_v1 import (
    v1_caso_1,
    v1_caso_2,
    v1_caso_3,
    v1_caso_4,
)


def entradas_v1(datos: dict[str, Any]) -> list[dict[str, Any]]:
    """Retorna las entradas de catálogo para V1.1 a V1.4."""
    return [
        {
            "id": "V1.1",
            "punto": "Punto V1",
            "match": "contiene",
            "nombre": "de una 500 mil o 12 cuotas de 50 mil determinístico",
            "ejecutar": lambda: v1_caso_1(datos),
            "esperado": "Intent: cuotas_vs_contado",
        },
        {
            "id": "V1.2",
            "punto": "Punto V1",
            "match": "contiene",
            "nombre": "contado en USD y cuotas en ARS con cotización oficial",
            "ejecutar": lambda: v1_caso_2(datos),
            "esperado": "Lo calculé con el dólar oficial de hoy",
        },
        {
            "id": "V1.3",
            "punto": "Punto V1",
            "match": "contiene",
            "nombre": "me puedo permitir algo de medio palo determinístico",
            "ejecutar": lambda: v1_caso_3(datos),
            "esperado": "Intent: puede_permitirse",
        },
        {
            "id": "V1.4",
            "punto": "Punto V1",
            "match": "contiene",
            "nombre": "6 csi o 300 mil contado determinístico",
            "ejecutar": lambda: v1_caso_4(datos),
            "esperado": "Intent: cuotas_vs_contado",
        },
    ]
