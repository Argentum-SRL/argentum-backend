"""
Nombre de una persona como clave (7.1 T0; en app/utils desde 7.14 D0).

Lo usan las deudas (todo lo de una misma persona va a un solo saldo) y la división de gastos
(nadie está dos veces en un grupo): "Juan", "juan " y "JUÁN" son la misma persona.
"""
from __future__ import annotations

import unicodedata


def clave_de_persona(nombre: str) -> str:
    """Clave para juntar todo lo de una misma persona (minúsculas, sin tildes, un espacio)."""
    sin_tildes = "".join(
        c for c in unicodedata.normalize("NFD", nombre or "") if unicodedata.category(c) != "Mn"
    )
    return " ".join(sin_tildes.lower().split())[:120]
