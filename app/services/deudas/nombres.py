"""
Nombre de la persona de una deuda (7.1 T0).

Todo lo de una misma persona va a un solo saldo (Splitwise): "Juan", "juan " y "JUÁN" son la
misma persona. La clave es el nombre en minúsculas, sin tildes y con un solo espacio.
"""
from __future__ import annotations

import unicodedata


def clave_de_persona(nombre: str) -> str:
    """Clave para juntar todo lo de una misma persona (minúsculas, sin tildes, un espacio)."""
    sin_tildes = "".join(
        c for c in unicodedata.normalize("NFD", nombre or "") if unicodedata.category(c) != "Mn"
    )
    return " ".join(sin_tildes.lower().split())[:120]
