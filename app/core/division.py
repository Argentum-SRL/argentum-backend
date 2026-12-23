"""
Valores de la división de gastos (7.14 D0) que comparten el modelo, el motor y la API.
"""
from __future__ import annotations

from enum import Enum


class ModoReparto(str, Enum):
    """Cómo se divide lo que no es propina, cubierto ni envío."""

    IGUALES = "iguales"  # partes iguales, con ajustes de más o de menos por persona
    PARTES = "partes"  # dos porciones para uno, una para otro
    PORCENTAJE = "porcentaje"
    MONTOS = "montos"  # a mano; los vacíos se reparten lo que falta
    ITEMS = "items"  # por consumo


class TipoExtra(str, Enum):
    """Lo que se suma a la cuenta y pagan todos."""

    PROPINA = "propina"
    CUBIERTO = "cubierto"
    ENVIO = "envio"
    OTRO = "otro"


class FormaExtra(str, Enum):
    """Cómo se reparte un extra entre todos."""

    IGUALES = "iguales"
    PROPORCIONAL = "proporcional"


# Costumbre: la propina es un porcentaje de lo consumido; el cubierto se cobra por persona y el
# envío es uno solo para todos.
FORMA_HABITUAL = {
    TipoExtra.PROPINA: FormaExtra.PROPORCIONAL,
    TipoExtra.CUBIERTO: FormaExtra.IGUALES,
    TipoExtra.ENVIO: FormaExtra.IGUALES,
    TipoExtra.OTRO: FormaExtra.PROPORCIONAL,
}
