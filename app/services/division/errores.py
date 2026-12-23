"""
Errores de la división de gastos (7.14 D0).

Los servicios de división no importan fastapi (regla DV2 de tests/division): frenan con
ErrorDivision y el router lo pasa a la respuesta con el mismo texto y código. Todos los textos
cumplen REGLAS_TEXTOS_WEB.md (los revisa tests/division/test_division_api.py).
"""
from __future__ import annotations


class ErrorDivision(Exception):
    """Algo que la persona tiene que corregir (400) o que no existe (404)."""

    def __init__(self, mensaje: str, codigo: int = 400) -> None:
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.codigo = codigo


# Personas
FALTAN_PERSONAS = "Agregá al menos 2 personas para dividir."
FALTA_NOMBRE = "Escribí el nombre de cada persona."
PERSONA_REPETIDA = "Hay dos personas con el mismo nombre. Cambiá uno."
PERSONA_NO_ESTA = "Un consumo tiene una persona que no está en la lista. Revisalo."
NADIE_PAGA = "Dejá al menos una persona que pague."

# Montos
FALTA_TOTAL = "Ingresá cuánto se gastó o cuánto puso cada persona."
TOTAL_CERO = "Ingresá un monto mayor a 0."
MONTO_NEGATIVO = "Ingresá montos mayores a 0."
PAGOS_NO_SUMAN = "Lo que puso cada persona no suma el total. Revisá los montos."
EXTRAS_DE_MAS = "La propina, el cubierto y el envío suman más que el total. Revisá los montos."

# Forma de dividir
FALTAN_CONSUMOS = "Agregá al menos un consumo."
AJUSTES_DE_MAS = "Los ajustes suman más que el total. Revisá los montos."
PARTES_CERO = "Ingresá al menos una parte mayor a 0."
PORCENTAJE_NO_SUMA = "Los porcentajes tienen que sumar 100."
MONTOS_NO_SUMAN = "Los montos de cada persona no suman el total. Revisalos o dejá uno vacío."

TODOS = (
    FALTAN_PERSONAS,
    FALTA_NOMBRE,
    PERSONA_REPETIDA,
    PERSONA_NO_ESTA,
    NADIE_PAGA,
    FALTA_TOTAL,
    TOTAL_CERO,
    MONTO_NEGATIVO,
    PAGOS_NO_SUMAN,
    EXTRAS_DE_MAS,
    FALTAN_CONSUMOS,
    AJUSTES_DE_MAS,
    PARTES_CERO,
    PORCENTAJE_NO_SUMA,
    MONTOS_NO_SUMAN,
)
