"""
División de gastos (bloque 7.14): grupos que comparten gastos y calculadora rápida.

Puerta pública: el resto de la app usa solo lo de __all__. Los módulos internos (calculo, pases,
calculadora, cuenta y los que vengan) los usan solo este paquete, app/routers/division.py y
app/routers/whatsapp/division_*.py. Lo controla
tests/division/test_division_arquitectura_estatico.py.
"""
from app.services.division.cuenta import desvincular_usuario

__all__ = ["desvincular_usuario"]
