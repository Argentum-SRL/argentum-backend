"""
Bancos y billeteras del catálogo que publican la tasa de su plazo fijo en pesos (VE, D-TNA).

Para cada id de app/core/entidades.py:
- "argentinadatos": nombre de la entidad en ArgentinaDatos (finanzas/tasas/plazoFijo, que
  arma el comparador de plazos fijos del BCRA), o None si no está ahí.
- "bcra": código de entidad del BCRA (API de Transparencia, PlazosFijos), o None.
Las billeteras que no hacen plazos fijos no están. Los nombres se comparan normalizados
(minúsculas, sin acentos, solo letras y números).
"""
from __future__ import annotations

from typing import Optional

from app.core.entidades import normalizar_texto

PLAZO_FIJO_ENTIDADES: dict[str, dict[str, Optional[object]]] = {
    "nacion": {"argentinadatos": "BANCO DE LA NACION ARGENTINA", "bcra": 11},
    "galicia": {"argentinadatos": "BANCO DE GALICIA Y BUENOS AIRES S.A.", "bcra": 7},
    "bbva": {"argentinadatos": "BANCO BBVA ARGENTINA S.A.", "bcra": 17},
    "santander": {"argentinadatos": "BANCO SANTANDER ARGENTINA S.A.", "bcra": 72},
    "provincia": {"argentinadatos": "BANCO DE LA PROVINCIA DE BUENOS AIRES", "bcra": 14},
    "macro": {"argentinadatos": "BANCO MACRO S.A.", "bcra": 285},
    "icbc": {
        "argentinadatos": "INDUSTRIAL AND COMMERCIAL BANK OF CHINA (ARGENTINA) S.A.U.",
        "bcra": 15,
    },
    "credicoop": {"argentinadatos": "BANCO CREDICOOP COOPERATIVO LIMITADO", "bcra": 191},
    "hipotecario": {"argentinadatos": "BANCO HIPOTECARIO S.A.", "bcra": 44},
    "supervielle": {"argentinadatos": None, "bcra": 27},
    "hsbc": {"argentinadatos": None, "bcra": 150},
    "bancosantafe": {"argentinadatos": None, "bcra": 330},
    "brubank": {"argentinadatos": "Brubank", "bcra": 143},
    "uala": {"argentinadatos": "UALA", "bcra": 384},
    "cocos": {"argentinadatos": "Cocos", "bcra": None},
    "naranjax": {"argentinadatos": None, "bcra": 45030},
}

def clave_plazo_fijo(entidad_id: str) -> str:
    """Clave con la que se guarda en tasas_entidades la tasa de plazo fijo de una entidad."""
    return f"PF {entidad_id}"


def entidad_por_nombre_argentinadatos(nombre: Optional[str]) -> Optional[str]:
    """Id del catálogo para un nombre de ArgentinaDatos, o None si no está."""
    if not nombre:
        return None
    buscado = normalizar_texto(nombre)
    for ent_id, datos in PLAZO_FIJO_ENTIDADES.items():
        nombre_ad = datos.get("argentinadatos")
        if nombre_ad and normalizar_texto(str(nombre_ad)) == buscado:
            return ent_id
    return None


def entidad_por_codigo_bcra(codigo: object) -> Optional[str]:
    """Id del catálogo para un código de entidad del BCRA, o None si no está."""
    try:
        cod = int(str(codigo))
    except (TypeError, ValueError):
        return None
    for ent_id, datos in PLAZO_FIJO_ENTIDADES.items():
        if datos.get("bcra") == cod:
            return ent_id
    return None
