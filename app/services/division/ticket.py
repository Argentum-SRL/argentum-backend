"""
Armado del borrador de un gasto a partir de un ticket leído y conversión desde otra moneda
(7.14 D4). Servicio puro: sin base de datos, sin IA y sin routers; todo en Decimal y Fraction.
"""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from fractions import Fraction
from typing import Any, Optional

from app.core.division import ModoReparto
from app.core.ticket import TicketLeido
from app.models.usuario import Moneda
from app.services.division import errores
from app.services.division.calculo import CERO, a_centavos, a_pesos, redondear
from app.services.division.errores import ErrorDivision
from app.services.division.ticket_avisos import armar_avisos
from app.services.division.ticket_cierre import ResultadoCierre, probar_cierre
from app.services.division.ticket_cuentas import (
    aplicar_producto_a_consumos,
    aplicar_promos,
    armar_consumos,
    armar_extras,
    limpiar_renglones,
    redondear_centavos,
)

def _tolerancia_moneda(moneda: Optional[str]) -> Decimal:
    return Decimal("0.05") if moneda == "USD" else Decimal("1")


def _redondear_fraccion_centavos(valor: Fraction) -> int:
    """Redondea una fracción positiva en centavos con ROUND_HALF_UP."""
    num, den = valor.numerator, valor.denominator
    return (2 * num + den) // (2 * den)


def armar_borrador(leido: TicketLeido, moneda_grupo: Moneda) -> dict[str, Any]:
    """Arma el borrador editable de un gasto a partir de un TicketLeido."""
    moneda_grupo_str = moneda_grupo.value if hasattr(moneda_grupo, "value") else str(moneda_grupo)
    tolerancia = _tolerancia_moneda(leido.moneda)
    total_leido = redondear_centavos(leido.total) if leido.total is not None else None

    limpio = limpiar_renglones(leido.renglones)
    if total_leido is not None and limpio.consumos:
        limpio, res_cierre = probar_cierre(limpio, total_leido, tolerancia)
    else:
        res_cierre = ResultadoCierre(False, False, False, False, False, False)
    todos_leidos = limpio.otros_sin_importe == 0 and all(
        c.importe is not None for c in limpio.consumos
    )

    consumos_base = (
        aplicar_producto_a_consumos(limpio.consumos)
        if res_cierre.usar_producto
        else limpio.consumos
    )
    desc_comunes_activos = [] if res_cierre.quitar_desc else limpio.desc_comunes
    consumos_post, descuentos, _sin_costo_extra = aplicar_promos(
        consumos_base, desc_comunes_activos
    )

    # Descuentos y recargos de banco (regla E5: de quien pagó salvo que se comparta).
    b_total = CERO if res_cierre.quitar_banco else sum((d.importe or CERO for d in limpio.desc_banco), CERO)
    r_total = sum((r.importe or CERO for r in limpio.rec_banco), CERO)
    neto_banco = redondear_centavos(b_total - r_total)

    ajuste: Optional[dict[str, Any]] = None
    if neto_banco > CERO:
        ajuste = {"tipo": "descuento", "monto": neto_banco, "compartir": False}
    elif neto_banco < CERO:
        ajuste = {"tipo": "recargo", "monto": abs(neto_banco), "compartir": False}

    total_pagado = total_leido
    if total_leido is not None:
        candidato_total = redondear_centavos(total_leido + neto_banco)
        if candidato_total > CERO:
            total_gasto: Optional[Decimal] = candidato_total
        else:
            total_gasto = total_leido
            ajuste = None
    else:
        total_gasto = None

    # Propina quitada del total pasa a propina_sugerida.
    propina_quitada = (
        redondear_centavos(sum((e.importe or CERO for e in limpio.extras if e.tipo == "propina"), CERO))
        if res_cierre.quitar_prop
        else CERO
    )
    if propina_quitada > CERO:
        propina_sugerida: Optional[Decimal] = propina_quitada
    elif leido.propina_sugerida is not None and leido.propina_sugerida > CERO:
        propina_sugerida = redondear_centavos(leido.propina_sugerida)
    else:
        propina_sugerida = None

    extras_salida = armar_extras(limpio.extras, res_cierre.quitar_imp, res_cierre.quitar_prop)
    suma_extras = redondear_centavos(sum((e["monto"] for e in extras_salida), CERO))
    suma_desc_gen = redondear_centavos(sum((d["monto"] for d in descuentos), CERO))

    consumos_salida = armar_consumos(
        consumos=consumos_post,
        total_gasto=total_gasto,
        suma_extras=suma_extras,
        suma_desc_gen=suma_desc_gen,
        otros_sin_importe=limpio.otros_sin_importe,
        cierra=res_cierre.cierra,
        tolerancia=tolerancia,
        en_texto=leido.en_texto,
    )

    suma_consumos = redondear_centavos(
        sum((c["monto"] for c in consumos_salida if c["monto"] is not None), CERO)
    )
    suma_antes_corte = redondear_centavos(suma_consumos + suma_extras)

    cierra = res_cierre.cierra and todos_leidos
    extras_exceden_total = (
        total_gasto is not None and bool(extras_salida) and suma_extras >= total_gasto
    )

    if extras_exceden_total:
        extras_salida = []
        consumos_salida = []
        modo = ModoReparto.IGUALES.value
        cierra = False
    elif not consumos_salida or all(
        c["monto"] is None and c["monto_sugerido"] is None for c in consumos_salida
    ):
        consumos_salida = []
        modo = ModoReparto.IGUALES.value
        cierra = False
    else:
        modo = ModoReparto.ITEMS.value

    suma_final = redondear_centavos(
        sum((c["monto"] for c in consumos_salida if c["monto"] is not None), CERO)
        + sum((e["monto"] for e in extras_salida), CERO)
    )
    suma_para_no_cierra = redondear_centavos(suma_antes_corte - suma_desc_gen)

    if total_gasto is None:
        neto_sugerido = redondear_centavos(suma_final - suma_desc_gen)
        total_sugerido: Optional[Decimal] = (
            neto_sugerido if (todos_leidos and neto_sugerido > CERO) else None
        )
    else:
        total_sugerido = None

    if total_gasto is not None and todos_leidos and modo == ModoReparto.ITEMS.value:
        diferencia: Optional[Decimal] = redondear_centavos(total_gasto - suma_final)
    else:
        diferencia = None

    descripcion = " ".join((leido.comercio or "").split())[:120] or "Ticket"
    moneda_leida = leido.moneda_escrita if leido.moneda is None else None

    avisos = armar_avisos(
        leido=leido,
        moneda_grupo=moneda_grupo_str,
        total=total_gasto,
        modo=modo,
        consumos=consumos_salida,
        otros_sin_importe=limpio.otros_sin_importe,
        descuentos=descuentos,
        ajuste=ajuste,
        quitar_banco=res_cierre.quitar_banco,
        propina_sugerida=propina_sugerida,
        todos_leidos=todos_leidos,
        cierra=cierra,
        extras_exceden_total=extras_exceden_total,
        suma_para_no_cierra=suma_para_no_cierra,
    )

    return {
        "documento": leido.documento,
        "descripcion": descripcion,
        "categoria": leido.categoria,
        "fecha": leido.fecha,
        "moneda": leido.moneda,
        "moneda_leida": moneda_leida,
        "total": total_gasto,
        "total_pagado": total_pagado,
        "total_sugerido": total_sugerido,
        "modo": modo,
        "consumos": consumos_salida,
        "extras": extras_salida,
        "descuentos": descuentos,
        "ajuste": ajuste,
        "propina_sugerida": propina_sugerida,
        "medio_pago": leido.medio_pago,
        "suma": suma_final,
        "diferencia": diferencia,
        "cierra": cierra,
        "avisos": avisos,
    }


def convertir(
    total: Decimal,
    total_pagado: Decimal,
    pagado: Decimal,
    consumos: Sequence[Decimal],
    extras: Sequence[Decimal],
) -> dict[str, Any]:
    """
    Convierte un ticket en otra moneda al monto pagado en pesos o dólares.
    Escala consumos, extras y diferencia en fracciones exactas y los redondea juntos con
    calculo.redondear para que sumen el total nuevo sin perder centavos.
    """
    total_d = Decimal(total)
    total_pagado_d = Decimal(total_pagado)
    pagado_d = redondear_centavos(Decimal(pagado))
    if total_d <= CERO or total_pagado_d <= CERO or pagado_d <= CERO:
        raise ErrorDivision(errores.TOTAL_CERO)

    consumos_d = [Decimal(c) for c in consumos]
    extras_d = [Decimal(e) for e in extras]
    if any(c <= CERO for c in consumos_d) or any(e <= CERO for e in extras_d):
        raise ErrorDivision(errores.MONTO_NEGATIVO)

    f_total = Fraction(total_d)
    f_total_pagado = Fraction(total_pagado_d)
    f_pagado = Fraction(pagado_d)

    total_nuevo_cent = max(
        1, _redondear_fraccion_centavos(f_total * f_pagado / f_total_pagado * 100)
    )
    total_nuevo = a_pesos(total_nuevo_cent)

    escala = Fraction(a_centavos(total_nuevo)) / f_total
    suma_vieja = sum((Fraction(c) for c in consumos_d), Fraction(0)) + sum(
        (Fraction(e) for e in extras_d), Fraction(0)
    )
    dif_vieja = f_total - suma_vieja

    exactas: dict[tuple[str, int], Fraction] = {}
    for i, c in enumerate(consumos_d):
        exactas[("c", i)] = Fraction(c) * escala
    for i, e in enumerate(extras_d):
        exactas[("e", i)] = Fraction(e) * escala
    if dif_vieja != 0 or not exactas:
        exactas[("d", 0)] = dif_vieja * escala

    redondeados = redondear(exactas)
    consumos_nuevos = [a_pesos(max(1, redondeados[("c", i)])) for i in range(len(consumos_d))]
    extras_nuevos = [a_pesos(max(1, redondeados[("e", i)])) for i in range(len(extras_d))]
    ajuste = redondear_centavos(total_nuevo - pagado_d)

    return {
        "total": total_nuevo,
        "consumos": consumos_nuevos,
        "extras": extras_nuevos,
        "ajuste": ajuste,
    }
