"""
Nombre de la persona de una deuda (7.1 T0).

Todo lo de una misma persona va a un solo saldo (Splitwise): "Juan", "juan " y "JUÁN" son la
misma persona. Desde 7.14 D0 la clave vive en app/utils/nombres.py, porque la división de
gastos usa la misma; acá queda el nombre de siempre para los módulos de deudas.
"""
from __future__ import annotations

from app.utils.nombres import clave_de_persona

__all__ = ["clave_de_persona"]
