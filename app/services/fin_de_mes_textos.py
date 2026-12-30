"""
app/services/fin_de_mes_textos.py — Generación pura de textos para la tarjeta de fin de mes y WhatsApp.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from app.routers.whatsapp.aviso_frescura_wpp import linea_frescura_wpp
from app.utils.formato import formatear_monto


def _m(x: Optional[Decimal]) -> str:
    """Formatea un monto en ARS sin decimales."""
    return formatear_monto(x, "ARS", con_decimales=False)


def _m_aprox(x: Optional[Decimal]) -> str:
    """Formatea un monto aproximado en ARS redondeado al mil si es >= $1.000."""
    if x is None:
        return "$0"
    if abs(x) >= Decimal("1000"):
        redondeado = (x / Decimal("1000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal("1000")
        return _m(redondeado)
    return _m(x)


def signo(y: Decimal) -> str:
    """Devuelve el monto formateado con prefijo '+' si es positivo, '-' si es negativo o '$0'."""
    if y > Decimal("0"):
        return "+" + _m(y)
    if y < Decimal("0"):
        return _m(y)
    return "$0"


def linea_cobertura(factor: Decimal) -> Optional[str]:
    """Genera la advertencia cuando la cobertura histórica es imperfecta."""
    if factor > Decimal("1"):
        return (
            "Como puede faltar algo por cargar, "
            "te doy un número más bajo y uno más alto."
        )
    return None


def texto_rango(bajo: Optional[Decimal], alto: Optional[Decimal]) -> str:
    """Devuelve la frase del rango en formato Unos $X o Entre $X y $Y."""
    if bajo == alto:
        return f"Unos {_m(bajo)}"
    return f"Entre {_m(bajo)} y {_m(alto)}"


def _nota_techo(r: Any) -> Optional[str]:
    """Aclaración del extremo alto cuando suele entrar algo más sin fecha fija (>= $1.000)."""
    ingreso_posible = Decimal(str(getattr(r, "ingreso_posible", Decimal("0")) or Decimal("0")))
    ingreso_esperado = Decimal(str(getattr(r, "ingreso_esperado", Decimal("0")) or Decimal("0")))
    diferencia = ingreso_posible - ingreso_esperado
    if diferencia < Decimal("1000"):
        return None
    return f"Suele entrarte algo más, hasta {_m_aprox(diferencia)}. No lo cuento como seguro."


def _armar_progreso_ciclo(r: Any) -> Dict[str, Any]:
    """Calcula el avance temporal del ciclo actual para la barra de progreso."""
    dias_totales = max(
        int(getattr(r, "dias_totales", 0) or ((r.fin_ciclo - r.inicio_ciclo).days + 1)),
        1,
    )
    dias_transcurridos = max(
        1,
        min(
            int(getattr(r, "dias_transcurridos", 0) or ((r.hoy - r.inicio_ciclo).days + 1)),
            dias_totales,
        ),
    )
    dias_restantes = max(
        int(getattr(r, "dias_restantes", (r.fin_ciclo - r.hoy).days)),
        0,
    )
    porcentaje = int(
        (Decimal(dias_transcurridos) * Decimal("100") / Decimal(dias_totales)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    if getattr(r, "esperando_cobro", False):
        etiqueta_der = "Esperando tu cobro"
    elif dias_restantes == 0:
        etiqueta_der = "Último día de tu mes"
    elif dias_restantes == 1:
        etiqueta_der = "Falta 1 día"
    else:
        etiqueta_der = f"Faltan {dias_restantes} días"

    return {
        "porcentaje": max(0, min(100, porcentaje)),
        "etiqueta_izq": f"Día {dias_transcurridos} de {dias_totales}",
        "etiqueta_der": etiqueta_der,
    }


def _armar_filas_tarjeta(
    r: Any,
    linea_riesgo: Optional[str],
    linea_cobertura_val: Optional[str],
) -> List[Dict[str, Any]]:
    """Arma las filas explicativas de la tarjeta ¿Cómo llegás a fin de mes?."""
    dias_restantes = max(
        int(getattr(r, "dias_restantes", (r.fin_ciclo - r.hoy).days)),
        0,
    )
    total_compromisos = Decimal(str(getattr(r, "total_compromisos_ars", Decimal("0")) or Decimal("0")))
    rango_obj = getattr(r, "rango", None)
    gasto_bajo = getattr(rango_obj, "gasto_restante_bajo", None) if rango_obj is not None else None
    gasto_alto = getattr(rango_obj, "gasto_restante_alto", None) if rango_obj is not None else None

    # 1. Cómo se arma este número (puente transparente)
    if total_compromisos > Decimal("0"):
        texto_cuenta = (
            f"Partís de {_m(r.libre_ars)} libres hoy, "
            f"ya descontando {_m(total_compromisos)} en pagos pendientes."
        )
    else:
        texto_cuenta = f"Partís de {_m(r.libre_ars)} libres hoy, sin pagos pendientes antes del cierre."

    cobros_en_ciclo = int(getattr(r, "cobros_en_ciclo", 1))
    cobro_atrasado = bool(getattr(r, "cobro_atrasado", False))
    cobro_estimado = bool(getattr(r, "cobro_estimado", False))
    sufijo_est = " (estimado)" if cobro_estimado else ""

    notas_cuenta: List[str] = []
    if r.cobra_en_ciclo and r.proximo_ingreso and r.ingreso_esperado > Decimal("0"):
        if cobros_en_ciclo > 1:
            notas_cuenta.append(
                f"Suma los {cobros_en_ciclo} cobros habituales que te faltan: +{_m(r.ingreso_esperado)}{sufijo_est}."
            )
        elif cobro_atrasado:
            notas_cuenta.append(
                f"Suma tu cobro habitual del {r.proximo_ingreso:%d/%m}, que todavía no entró: +{_m(r.ingreso_esperado)}{sufijo_est}."
            )
        else:
            notas_cuenta.append(
                f"Suma tu cobro habitual del {r.proximo_ingreso:%d/%m}: +{_m(r.ingreso_esperado)}{sufijo_est}."
            )
    nota_techo = _nota_techo(r)
    if nota_techo is not None:
        notas_cuenta.append(nota_techo)
    if dias_restantes == 0:
        notas_cuenta.append("Como hoy termina tu mes, ya no resta gastos estimados.")
    elif gasto_bajo is not None and gasto_alto is not None:
        tramo = "el día que falta" if dias_restantes == 1 else f"los {dias_restantes} días que faltan"
        if gasto_bajo == gasto_alto:
            notas_cuenta.append(f"Resta unos {_m(gasto_bajo)} de gastos cotidianos para {tramo}.")
        else:
            notas_cuenta.append(
                f"Resta entre {_m(gasto_bajo)} y {_m(gasto_alto)} de gastos cotidianos para {tramo}."
            )

    fila_cuenta = {
        "id": "cuenta",
        "titulo": "Cómo se arma este número",
        "estado": "neutral",
        "texto": texto_cuenta,
        "notas": notas_cuenta,
    }

    # 2. Tu ritmo de gasto diario (micro-pacing conductual)
    ritmo_actual = getattr(r, "ritmo_diario_actual", None)
    ritmo_habitual = getattr(r, "ritmo_diario_habitual", None)
    gasto_actual = Decimal(str(getattr(r, "gasto_cotidiano_actual", Decimal("0")) or Decimal("0")))
    notas_ritmo: List[str] = []
    de_hoy = ", a precios de hoy" if getattr(r, "a_precios_de_hoy", False) else ""

    if ritmo_habitual is not None and ritmo_habitual > Decimal("0"):
        actual = Decimal(str(ritmo_actual or Decimal("0")))
        if actual <= Decimal("0"):
            estado_ritmo = "bien"
            texto_ritmo = "Todavía no registraste gastos cotidianos este mes."
            notas_ritmo.append(
                f"En tus últimos {r.ciclos} meses gastaste unos {_m_aprox(ritmo_habitual)} por día{de_hoy}."
            )
        elif actual <= ritmo_habitual * Decimal("1.10"):
            estado_ritmo = "bien"
            texto_ritmo = f"Venís gastando unos {_m_aprox(actual)} por día en gastos cotidianos."
            if actual < ritmo_habitual * Decimal("0.90"):
                notas_ritmo.append(
                    f"En tus últimos {r.ciclos} meses fue de unos {_m_aprox(ritmo_habitual)} por día{de_hoy}: venís por debajo."
                )
            else:
                notas_ritmo.append(
                    f"En tus últimos {r.ciclos} meses fue de unos {_m_aprox(ritmo_habitual)} por día{de_hoy}: venís parejo."
                )
        else:
            estado_ritmo = "atencion"
            texto_ritmo = f"Venís gastando unos {_m_aprox(actual)} por día en gastos cotidianos."
            notas_ritmo.append(
                f"En tus últimos {r.ciclos} meses fue de unos {_m_aprox(ritmo_habitual)} por día{de_hoy}: venís más arriba."
            )

        if r.factor_cobertura > Decimal("1"):
            notas_ritmo.append("Si faltan gastos por cargar, tu ritmo real puede ser un poco mayor.")
    else:
        estado_ritmo = "neutral"
        texto_ritmo = f"Llevás {_m(gasto_actual)} en gastos cotidianos este mes."

    fila_ritmo = {
        "id": "ritmo",
        "titulo": "Tu ritmo de gasto diario",
        "estado": estado_ritmo,
        "texto": texto_ritmo,
        "notas": notas_ritmo,
    }

    # 3. Qué tan holgado llegás (frecuencia natural + hito + cobertura)
    notas_respaldo: List[str] = []
    if linea_riesgo is not None:
        estado_respaldo = "atencion"
        texto_respaldo = linea_riesgo
    elif r.rango_bajo is not None and r.rango_bajo < Decimal("0"):
        estado_respaldo = "atencion"
        texto_respaldo = "En el escenario más ajustado podrías quedar abajo de $0."
    else:
        estado_respaldo = "bien"
        texto_respaldo = f"Con este margen, te habría alcanzado en tus últimos {r.ciclos} meses."

    if r.proximo_ingreso is not None and not r.cobra_en_ciclo:
        rango_dias = getattr(r, "proximo_cobro_rango", None)
        if rango_dias is not None:
            notas_respaldo.append(
                f"Tu próximo cobro suele llegar entre el {rango_dias[0]} y el {rango_dias[1]}."
            )
        else:
            notas_respaldo.append(
                f"Tu próximo cobro habitual suele llegar alrededor del {r.proximo_ingreso:%d/%m}."
            )
    if linea_cobertura_val is not None:
        notas_respaldo.append(linea_cobertura_val)

    fila_respaldo = {
        "id": "respaldo",
        "titulo": "Qué tan holgado llegás",
        "estado": estado_respaldo,
        "texto": texto_respaldo,
        "notas": notas_respaldo,
    }

    return [fila_cuenta, fila_ritmo, fila_respaldo]


def textos_tarjeta(r: Any) -> Optional[Dict[str, Any]]:
    """
    Genera los textos para la tarjeta web ¿Cómo llegás a fin de mes?.
    Retorna None si el estado no es 'completo'.
    """
    if r.estado != "completo":
        return None

    fin_ciclo = r.fin_ciclo
    proximo_ingreso = r.proximo_ingreso

    cobros_en_ciclo = int(getattr(r, "cobros_en_ciclo", 1))
    cobro_atrasado = bool(getattr(r, "cobro_atrasado", False))

    if r.cobra_en_ciclo and proximo_ingreso:
        if cobros_en_ciclo > 1:
            subtitulo = (
                f"Es con lo que llegarías al {fin_ciclo:%d/%m}, "
                f"contando los {cobros_en_ciclo} cobros que te faltan."
            )
        elif cobro_atrasado:
            subtitulo = (
                f"Es con lo que llegarías al {fin_ciclo:%d/%m}, "
                f"contando tu cobro del {proximo_ingreso:%d/%m}, que todavía no entró."
            )
        else:
            subtitulo = (
                f"Es con lo que llegarías al {fin_ciclo:%d/%m}, "
                f"contando tu cobro del {proximo_ingreso:%d/%m}."
            )
    elif getattr(r, "cobro_sin_sumar", None):
        subtitulo = (
            f"Es con lo que llegarías al {fin_ciclo:%d/%m} "
            f"sin contar tu cobro del {r.cobro_sin_sumar:%d/%m}, que todavía no entró."
        )
    else:
        subtitulo = f"Es con lo que llegarías al {fin_ciclo:%d/%m}, cuando termina tu mes."

    linea_riesgo = None
    if r.veces is not None and r.veces >= 1:
        linea_riesgo = f"En {r.veces} de tus últimos {r.ciclos} meses no te alcanzó."

    linea_cobro = None
    if (
        r.cobra_en_ciclo
        and proximo_ingreso
        and not cobro_atrasado
        and r.libre_hasta_cobro is not None
        and _m(r.libre_hasta_cobro) != _m(r.libre_ars)
    ):
        rango_dias = getattr(r, "proximo_cobro_rango", None)
        if rango_dias is not None:
            cuando = f"entre el {rango_dias[0]} y el {rango_dias[1]}"
        else:
            cuando = f"el {proximo_ingreso:%d/%m}"
        if r.libre_hasta_cobro < Decimal("0") and _m(abs(r.libre_hasta_cobro)) != "$0":
            linea_cobro = (
                f"Hasta tu próximo cobro ({cuando}) te faltan {_m(abs(r.libre_hasta_cobro))}."
            )
        else:
            linea_cobro = (
                f"Hasta tu próximo cobro ({cuando}) te quedan {_m(r.libre_hasta_cobro)}."
            )

    linea_cobertura_val = linea_cobertura(r.factor_cobertura)

    return {
        "titulo": "¿Cómo llegás a fin de mes?",
        "monto": texto_rango(r.rango_bajo, r.rango_alto),
        "subtitulo": subtitulo,
        "linea_riesgo": linea_riesgo,
        "linea_cobro": linea_cobro,
        "linea_cobertura": linea_cobertura_val,
        "progreso_ciclo": _armar_progreso_ciclo(r),
        "filas": _armar_filas_tarjeta(r, linea_riesgo, linea_cobertura_val),
    }


def linea_saldo(r: Any) -> str:
    """Genera la línea resumen de variación de saldo en el mes sin repetir el saldo actual."""
    if _m(abs(r.movimiento)) == "$0":
        return "Sin cambios en tu mes."
    return f"{signo(r.movimiento)} en tu mes (empezaste con {_m(r.saldo_inicio)})."


def mensaje_wpp(r: Any) -> str:
    """
    Genera el mensaje consolidado para responder 'consultar_proyeccion' en WhatsApp.
    Un solo mensaje con líneas unidas por '\n', cada una de 90 caracteres o menos.
    """
    lineas: List[str] = []

    if r.estado == "completo":
        fin_ciclo = r.fin_ciclo
        bajo = r.rango_bajo
        alto = r.rango_alto
        if bajo == alto:
            lineas.append(f"Llegarías al {fin_ciclo:%d/%m} con unos {_m(bajo)}.")
        else:
            lineas.append(f"Llegarías al {fin_ciclo:%d/%m} con entre {_m(bajo)} y {_m(alto)}.")

        if r.veces is not None and r.veces >= 1:
            lineas.append(f"En {r.veces} de tus últimos {r.ciclos} meses no te alcanzó.")

        cobro_atrasado = bool(getattr(r, "cobro_atrasado", False))
        if r.cobra_en_ciclo and r.proximo_ingreso:
            if cobro_atrasado:
                lineas.append(f"Cuento tu cobro del {r.proximo_ingreso:%d/%m}, que todavía no entró.")
            elif r.libre_hasta_cobro is not None:
                lineas.append(
                    f"Hasta tu cobro del {r.proximo_ingreso:%d/%m} te quedan {_m(r.libre_hasta_cobro)} libres."
                )

        nota_techo = _nota_techo(r)
        if nota_techo is not None:
            lineas.append(nota_techo)

        cob_txt = linea_cobertura(r.factor_cobertura)
        if cob_txt is not None:
            lineas.append(cob_txt)
    else:
        lineas.append("Todavía no tengo suficientes meses tuyos para decirte con cuánto llegás.")
        if r.libre_ars >= Decimal("0"):
            lineas.append(f"Hoy tenés {_m(r.libre_ars)} libres.")
        else:
            lineas.append(f"Hoy te faltan {_m(abs(r.libre_ars))} para cubrir lo que vence.")

    frescura_txt: Optional[str] = None
    if r.estado != "completo" and r.estado == "datos_viejos":
        frescura_txt = linea_frescura_wpp(r.frescura)

    if r.libre_usd != Decimal("0"):
        usd_fmt = formatear_monto(r.libre_usd, "USD", con_decimales=False)
        lineas.append(f"En dólares: {usd_fmt} libres.")

    if frescura_txt is not None:
        lineas.append(frescura_txt)

    return "\n".join(lineas)
