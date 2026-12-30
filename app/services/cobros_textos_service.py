"""Textos legibles y regla de día fijo para cobros de cada persona."""
from __future__ import annotations

from typing import Any

DIA_SIN_COBRO = 1

TEXTOS_REGLAS_NOMBRE: dict[str, str] = {
    "ultimo_dia_habil": "Último día hábil",
    "primer_dia_habil": "Primer día hábil",
    "dia_habil_2": "2.º día hábil",
    "dia_habil_3": "3.º día hábil",
    "dia_habil_4": "4.º día hábil",
    "dia_habil_5": "5.º día hábil",
    "dia_habil_6": "6.º día hábil",
    "dia_habil_7": "7.º día hábil",
    "dia_habil_8": "8.º día hábil",
    "dia_habil_9": "9.º día hábil",
    "dia_habil_10": "10.º día hábil",
    "ultimo_viernes": "Último viernes",
}

DIAS_SEMANA_PLURAL: dict[int, str] = {
    0: "lunes",
    1: "martes",
    2: "miércoles",
    3: "jueves",
    4: "viernes",
    5: "sábados",
    6: "domingos",
}


def texto_de_cobro(
    forma: str,
    regla: str | None = None,
    ajuste: str | None = None,
    desde_dia: int | None = None,
    hasta_dia: int | None = None,
    dia_semana: int | None = None,
) -> str:
    """Arma el texto legible de cómo y cuándo cobra la persona."""
    if forma == "mes":
        if regla:
            if regla in TEXTOS_REGLAS_NOMBRE:
                return TEXTOS_REGLAS_NOMBRE[regla]
            dia = int(regla)
            if ajuste == "anterior":
                return f"El {dia} o el día hábil anterior"
            if ajuste == "posterior":
                return f"El {dia} o el día hábil siguiente"
            return f"El {dia} de cada mes"
        if desde_dia is not None and hasta_dia is not None:
            return f"Entre el {desde_dia} y el {hasta_dia}"
        return "Una vez por mes"

    if forma == "quincena":
        if desde_dia is not None and hasta_dia is not None:
            return f"El {desde_dia} y el {hasta_dia}"
        return "Por quincena"

    if forma == "semana":
        if dia_semana is not None and dia_semana in DIAS_SEMANA_PLURAL:
            return f"Todos los {DIAS_SEMANA_PLURAL[dia_semana]}"
        return "Por semana"

    if forma == "cada_14":
        if dia_semana is not None and dia_semana in DIAS_SEMANA_PLURAL:
            return f"Cada 14 días, los {DIAS_SEMANA_PLURAL[dia_semana]}"
        return "Cada 14 días"

    if forma == "dia_o_trabajo":
        return "Por día o por trabajo"

    return "Sin fecha fija"


def texto_de_aprendido(aprendido: Any) -> str:
    """Arma el texto legible de un cobro aprendido."""
    if aprendido.forma == "mes":
        margen = aprendido.despues - aprendido.antes
        if margen <= 2 and aprendido.regla:
            return texto_de_cobro("mes", regla=aprendido.regla, ajuste=aprendido.ajuste)
        if aprendido.primer_dia is not None and aprendido.ultimo_dia is not None:
            return f"Entre el {aprendido.primer_dia} y el {aprendido.ultimo_dia}"
        return texto_de_cobro("mes", regla=aprendido.regla, ajuste=aprendido.ajuste)
    return texto_de_cobro(
        aprendido.forma,
        regla=aprendido.regla,
        ajuste=aprendido.ajuste,
        dia_semana=aprendido.dia_semana,
    )


def dia_de_siempre(cobro: Any) -> tuple[str, str, str | None]:
    """Devuelve (ciclo_tipo, ciclo_valor, ciclo_ajuste_direccion) para un cobro."""
    forma = cobro.get("forma") if isinstance(cobro, dict) else getattr(cobro, "forma", None)
    regla = cobro.get("regla") if isinstance(cobro, dict) else getattr(cobro, "regla", None)
    ajuste = cobro.get("ajuste") if isinstance(cobro, dict) else getattr(cobro, "ajuste", None)
    desde_dia = (
        cobro.get("desde_dia") if isinstance(cobro, dict) else getattr(cobro, "desde_dia", None)
    )
    hasta_dia = (
        cobro.get("hasta_dia") if isinstance(cobro, dict) else getattr(cobro, "hasta_dia", None)
    )

    if forma == "mes":
        if regla:
            if regla in TEXTOS_REGLAS_NOMBRE:
                return ("regla", regla, None)
            dir_ajuste = ajuste if ajuste in ("anterior", "posterior") else None
            return ("dia_fijo", str(int(regla)), dir_ajuste)
        if desde_dia is not None and hasta_dia is not None:
            largo = (hasta_dia - desde_dia) % 31
            medio = (desde_dia + largo // 2 - 1) % 31 + 1
            return ("dia_fijo", str(medio), None)
        return ("dia_fijo", "1", None)

    if forma == "quincena" and desde_dia is not None:
        return ("dia_fijo", str(desde_dia), None)

    return ("dia_fijo", "1", None)


def texto_deja_de_arrancar(dia: int = DIA_SIN_COBRO) -> str:
    """Aviso cuando el cobro que arranca el mes pasa a una forma que no puede arrancarlo."""
    return f"Con eso tu mes va a arrancar siempre el {dia} de cada mes."
