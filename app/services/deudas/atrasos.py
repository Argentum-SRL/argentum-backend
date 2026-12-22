"""
Qué significa un atraso, en criollo (7.1 T8a). Funciones puras: sin base ni llamadas afuera.

Con un banco o una billetera, los días de atraso cambian cómo te ve el Banco Central en su
Central de Deudores (hasta 31 días, normal; hasta 90, riesgo bajo; hasta 180, riesgo medio;
hasta un año, riesgo alto; más de un año, irrecuperable). Se actualiza una vez por mes y muestra
los últimos 24 meses (bcra.gob.ar, "Conocer qué es la Central de Deudores"). Con una persona no
hay nada de eso: alcanza con acordar otra fecha. Sin tono de reto y siempre con algo para hacer
(P3; efecto avestruz: la gente deja de mirar cuando espera malas noticias).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from app.services.deudas.calculo import situacion_central_deudores

# Último día de atraso de cada situación (la 5 no tiene).
_TOPE_DIAS = {1: 31, 2: 90, 3: 180, 4: 365}

_COMO_TE_VEN = {
    1: "Para los bancos seguís al día",
    2: "Para los bancos pasaste a riesgo bajo: puede ser más difícil que te den otro crédito",
    3: "Para los bancos pasaste a riesgo medio: es difícil que te den otro crédito",
    4: "Para los bancos pasaste a riesgo alto: es muy difícil que te den otro crédito",
    5: "Para los bancos es el nivel más alto de atraso",
}

PEDIR_PLAN = (
    "Si no llegás a pagar todo, pedile a la entidad un plan de pagos antes de sacar otro préstamo."
)
SALIDA = "Cuando pagás o acordás un plan de pagos, el cambio se ve en uno o dos meses."


@dataclass(frozen=True)
class ExplicacionAtraso:
    """El atraso de una deuda explicado: título, qué significa y qué hacer."""

    dias: int
    situacion: Optional[int]
    titulo: str
    texto: str
    que_hacer: str
    # Último día para pagar sin pasar al nivel siguiente (None con personas o en el último).
    hasta: Optional[date]


def _fecha(dia: date) -> str:
    """d/mm, como en todos los avisos (REGLAS_TEXTOS_WEB, C5)."""
    return f"{dia.day}/{dia.month:02d}"


def explicar_atraso(
    dias: int, con_entidad: bool, hoy: date, te_deben: bool = False
) -> Optional[ExplicacionAtraso]:
    """None si no hay atraso."""
    if dias <= 0:
        return None
    vencio = hoy - timedelta(days=dias)
    titulo = f"{dias} día de atraso" if dias == 1 else f"{dias} días de atraso"
    if not con_entidad:
        if te_deben:
            texto = f"Quedó en devolverte el {_fecha(vencio)}."
            hacer = "Si le diste más tiempo, cambiá la fecha en Editar y Argentum te avisa antes."
        else:
            texto = f"Quedaste en devolver el {_fecha(vencio)}."
            hacer = "Si necesitás más tiempo, acordá otra fecha y cambiala en Editar."
        return ExplicacionAtraso(dias, None, titulo, texto, hacer, None)
    situacion = situacion_central_deudores(dias)
    tope = _TOPE_DIAS.get(situacion)
    hasta = vencio + timedelta(days=tope) if tope is not None else None
    if situacion == 1:
        texto = f"{_COMO_TE_VEN[1]}. Si pagás hasta el {_fecha(hasta)}, eso no cambia."
    elif hasta is not None:
        texto = f"{_COMO_TE_VEN[situacion]}. Si pagás hasta el {_fecha(hasta)}, no sigue subiendo. {SALIDA}"
    else:
        texto = f"{_COMO_TE_VEN[5]}. Igual se puede salir. {SALIDA}"
    return ExplicacionAtraso(dias, situacion, titulo, texto, PEDIR_PLAN, hasta)
