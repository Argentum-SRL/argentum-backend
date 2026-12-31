"""
Qué de lo leído está de verdad sumado en el total del ticket (7.14 D4): IVA contenido, propina
sugerida, descuentos ya restados. Puro, todo en Decimal.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from app.services.division.calculo import CERO
from app.services.division.ticket_cuentas import (
    RenglonLimpio,
    ResultadoLimpieza,
    redondear_centavos,
)

# Orden de combinaciones (quitar_imp, quitar_prop, quitar_desc, quitar_banco) a probar.
_COMBINACIONES_CIERRE: tuple[tuple[bool, bool, bool, bool], ...] = (
    (False, False, False, False),
    (True, False, False, False),
    (False, True, False, False),
    (False, False, True, False),
    (True, True, False, False),
    (True, False, True, False),
    (False, True, True, False),
    (False, False, False, True),
    (True, False, False, True),
)


@dataclass(frozen=True)
class ResultadoCierre:
    cierra: bool
    quitar_imp: bool
    quitar_prop: bool
    quitar_desc: bool
    quitar_banco: bool
    usar_producto: bool


def _suma_consumos(consumos: list[RenglonLimpio], usar_producto: bool) -> Decimal:
    total = CERO
    for c in consumos:
        if usar_producto and c.cantidad is not None and c.precio_unitario is not None:
            prod = redondear_centavos(c.cantidad * c.precio_unitario)
            total += prod if prod > CERO else (c.importe or CERO)
        else:
            total += c.importe or CERO
    return total


def resolver_cierre(
    limpio: ResultadoLimpieza,
    total_leido: Decimal,
    tolerancia: Decimal,
) -> ResultadoCierre:
    """
    Prueba en orden qué conceptos están realmente sumados en `total_leido`.
    Primero con los importes leídos; si nada cierra, usando cantidad * precio_unitario.
    Si nada cierra, conserva todo salvo los impuestos si sacarlos acerca la suma al total.
    """
    x_base = sum(
        (e.importe or CERO for e in limpio.extras if e.tipo not in ("impuesto", "propina")),
        CERO,
    )
    x_imp = sum((e.importe or CERO for e in limpio.extras if e.tipo == "impuesto"), CERO)
    x_prop = sum((e.importe or CERO for e in limpio.extras if e.tipo == "propina"), CERO)
    d_comun = sum((d.importe or CERO for d in limpio.desc_comunes), CERO)
    b_banco = sum((d.importe or CERO for d in limpio.desc_banco), CERO)
    r_banco = sum((r.importe or CERO for r in limpio.rec_banco), CERO)

    hay_producto_distinto = any(
        c.cantidad is not None
        and c.precio_unitario is not None
        and redondear_centavos(c.cantidad * c.precio_unitario) != c.importe
        for c in limpio.consumos
    )
    pasadas = (False, True) if hay_producto_distinto else (False,)

    for usar_producto in pasadas:
        c_sum = _suma_consumos(limpio.consumos, usar_producto)
        for q_imp, q_prop, q_desc, q_banco in _COMBINACIONES_CIERRE:
            x_val = x_base + (CERO if q_imp else x_imp) + (CERO if q_prop else x_prop)
            d_val = CERO if q_desc else d_comun
            b_val = CERO if q_banco else b_banco
            neto = c_sum + x_val - d_val - b_val + r_banco
            if abs(neto - total_leido) <= tolerancia:
                return ResultadoCierre(True, q_imp, q_prop, q_desc, q_banco, usar_producto)

    # Nada cierra: sacar impuestos solo si deja la suma estrictamente más cerca del total.
    c_leido = _suma_consumos(limpio.consumos, False)
    neto_con_imp = c_leido + x_base + x_prop + x_imp - d_comun - b_banco + r_banco
    neto_sin_imp = c_leido + x_base + x_prop - d_comun - b_banco + r_banco
    sacar_imp = x_imp > CERO and abs(neto_sin_imp - total_leido) < abs(neto_con_imp - total_leido)
    return ResultadoCierre(False, sacar_imp, False, False, False, False)


def probar_cierre(
    limpio: ResultadoLimpieza, total_leido: Decimal, tolerancia: Decimal
) -> tuple[ResultadoLimpieza, ResultadoCierre]:
    """
    Prueba la cuenta aun con renglones sin importe. Si el resto ya da el total, esos renglones no
    cuestan nada (una aclaración, algo incluido) y se sacan. Si no, prueba con su monto sugerido.
    """
    nada = ResultadoCierre(False, False, False, False, False, False)
    if limpio.otros_sin_importe:
        return limpio, nada
    con_importe = [c for c in limpio.consumos if c.importe is not None]
    if len(con_importe) < len(limpio.consumos) and con_importe:
        sin_ellos = replace(limpio, consumos=con_importe)
        cierre = resolver_cierre(sin_ellos, total_leido, tolerancia)
        if cierre.cierra:
            return sin_ellos, cierre
    con_sugerido = [
        replace(c, importe=c.importe if c.importe is not None else c.monto_sugerido)
        for c in limpio.consumos
    ]
    if any(c.importe is None for c in con_sugerido):
        return limpio, nada
    return limpio, resolver_cierre(replace(limpio, consumos=con_sugerido), total_leido, tolerancia)
