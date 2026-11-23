# -*- coding: utf-8 -*-
"""
app/services/conveniencia_motor.py — Motor único de "Cuotas vs contado" (D-V1.2 y D-V1.4).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from sqlalchemy.orm import Session

from app.services.conveniencia_service import (
    comparar_cuotas_contado,
    linea_billetera,
    textos_conveniencia,
)
from app.services.cotizacion_reciente import (
    TEXTO_SIN_DOLAR,
    CotizacionNoDisponibleError,
    cotizacion_oficial_reciente,
)
from app.services.inflacion_esperada_service import inflacion_esperada
from app.utils.fecha import hoy_argentina
from app.utils.tasas import tna_a_mensual


def _norm_moneda(valor: Any, defecto: str = "ARS") -> str:
    if valor is None:
        return defecto
    txt = valor.value if hasattr(valor, "value") else str(valor)
    limpio = txt.strip().upper()
    return "USD" if limpio == "USD" else "ARS"


def _resolver_valor_cuota(
    entrada: dict[str, Any],
    contado_dec: Decimal,
    cant: int,
    sin_interes: bool,
) -> tuple[Decimal, float | None]:
    from app.services.tools_service import calcular_plan_cuotas

    val_cuota_in = entrada.get("valor_cuota")
    total_cuotas_in = entrada.get("precio_total_cuotas")
    tiene_interes = bool(entrada.get("tiene_interes"))
    tna_in = entrada.get("tna")
    interes_total: float | None = None

    if val_cuota_in is not None:
        valor_cuota_dec = Decimal(str(val_cuota_in))
        if tiene_interes and tna_in is not None:
            plan_tna = calcular_plan_cuotas(
                precio=contado_dec,
                cantidad=cant,
                tna=Decimal(str(tna_in)),
            )
            interes_total = float(plan_tna.interes)
        return valor_cuota_dec, interes_total

    if sin_interes:
        base_sin_int = (
            Decimal(str(total_cuotas_in))
            if total_cuotas_in is not None
            else contado_dec
        )
        valor_cuota_dec = (base_sin_int / Decimal(cant)).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )
        return valor_cuota_dec, None

    if tiene_interes and tna_in is not None:
        plan = calcular_plan_cuotas(
            precio=contado_dec,
            cantidad=cant,
            tna=Decimal(str(tna_in)),
        )
        return plan.monto_cuota, float(plan.interes)

    if total_cuotas_in is None:
        raise ValueError("Falta el valor de cuota o el total en cuotas.")
    return Decimal(str(total_cuotas_in)) / Decimal(cant), None


def _calcular_plata_invertida(
    contado_dec: Decimal,
    cant: int,
    valor_cuota_dec: Decimal,
    tna_billetera: Decimal,
    inflacion_lista: list[Decimal],
) -> tuple[str, float, float, Decimal]:
    r_b = tna_a_mensual(tna_billetera)
    s_k = contado_dec
    for _ in range(cant):
        s_k = s_k * (Decimal("1") + r_b) - valor_cuota_dec

    factor_inv = Decimal("1")
    for k in range(1, cant + 1):
        inf_k = (
            inflacion_lista[k - 1]
            if k - 1 < len(inflacion_lista)
            else inflacion_lista[-1]
        )
        factor_inv *= Decimal("1") + (Decimal(str(inf_k)) / Decimal("100"))

    remanente_dec = s_k / factor_inv
    saldo_final_r = s_k.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    remanente_r = remanente_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    pct_inv = (abs(remanente_dec) / contado_dec) * Decimal("100")
    pct_inv_r = pct_inv.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if pct_inv_r < Decimal("1"):
        resultado = "indiferente"
    elif s_k > Decimal("0"):
        resultado = "conviene_cuotas"
    else:
        resultado = "conviene_contado"

    return resultado, float(saldo_final_r), float(remanente_r), pct_inv_r


def resolver_conveniencia(
    db: Session | None,
    hoy: date | None,
    entrada: dict[str, Any],
) -> dict[str, Any]:
    """
    Motor único de "Cuotas vs contado" para web y WhatsApp (D-V1.2, D-V1.3, D-V1.4).
    Trabaja siempre en la moneda de las cuotas.
    """
    fecha_ref = hoy or hoy_argentina()
    cant = int(entrada["cantidad_cuotas"])
    contado_orig = Decimal(str(entrada["precio_contado"]))
    sin_interes = bool(entrada.get("sin_interes"))
    moneda_contado = _norm_moneda(entrada.get("moneda_contado"), "ARS")

    moneda_cuotas_raw = entrada.get("moneda_cuotas")
    if moneda_cuotas_raw is None:
        moneda_cuotas = moneda_contado if sin_interes else "ARS"
    else:
        moneda_cuotas = _norm_moneda(moneda_cuotas_raw, "ARS")

    cotizacion_venta: Decimal | None = None
    if moneda_contado != moneda_cuotas:
        cot_obj = cotizacion_oficial_reciente(db, fecha_ref)
        if cot_obj is None or cot_obj.venta is None:
            raise CotizacionNoDisponibleError(TEXTO_SIN_DOLAR)
        cotizacion_venta = Decimal(str(cot_obj.venta))
        if moneda_contado == "USD":
            contado_dec = (contado_orig * cotizacion_venta).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
        else:
            contado_dec = (contado_orig / cotizacion_venta).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
    else:
        contado_dec = contado_orig

    valor_cuota_dec, interes_total = _resolver_valor_cuota(
        entrada=entrada,
        contado_dec=contado_dec,
        cant=cant,
        sin_interes=sin_interes,
    )

    inf_propia = entrada.get("inflacion_mensual")
    if moneda_cuotas == "USD":
        inflacion_lista = [Decimal("0")]
        fuente_inflacion = "sin inflación en dólares"
    elif inf_propia is not None:
        inflacion_lista = [Decimal(str(inf_propia))]
        fuente_inflacion = "la inflación que pusiste"
    else:
        inf_esp = inflacion_esperada(db, fecha_ref, cant) if db else None
        if inf_esp is None or not inf_esp.tasas:
            raise ValueError("No hay datos de inflación disponibles.")
        inflacion_lista = list(inf_esp.tasas)
        fuente_inflacion = inf_esp.fuente_texto

    comp = comparar_cuotas_contado(
        precio_contado=contado_dec,
        cantidad=cant,
        valor_cuota=valor_cuota_dec,
        inflacion_mensual=inflacion_lista,
    )

    resultado = comp["resultado"]
    precio_total_cuotas = float(comp["total"])
    costo_real_total = float(comp["vp"])
    cuota_r = valor_cuota_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    monto_cuota = float(cuota_r)
    ahorro_real_final = round(abs(float(comp["diferencia_real"])), 2)
    porcentaje_ahorro_final = round(
        (abs(float(comp["diferencia_real"])) / float(contado_dec)) * 100,
        2,
    )

    tna_bill_in = entrada.get("tna_billetera_inversion")
    tna_bill_usada: float | None = None
    remanente_vpn: float | None = None
    saldo_final_inversion: float | None = None
    linea_billetera_txt: str | None = None

    if (
        moneda_cuotas == "ARS"
        and tna_bill_in is not None
        and Decimal(str(tna_bill_in)) > Decimal("0")
    ):
        tna_bill_dec = Decimal(str(tna_bill_in))
        tna_bill_usada = float(tna_bill_dec)
        res_inv, saldo_final_inversion, remanente_vpn, pct_inv_r = _calcular_plata_invertida(
            contado_dec=contado_dec,
            cant=cant,
            valor_cuota_dec=valor_cuota_dec,
            tna_billetera=tna_bill_dec,
            inflacion_lista=inflacion_lista,
        )
        resultado = res_inv
        ahorro_real_final = round(abs(remanente_vpn), 2)
        porcentaje_ahorro_final = float(pct_inv_r)
        linea_billetera_txt = linea_billetera(Decimal(str(remanente_vpn)))

    txts = textos_conveniencia(
        resultado=resultado,
        cantidad=cant,
        valor_cuota=cuota_r,
        total=comp["total"],
        extra=comp["extra"],
        extra_pct=comp["extra_pct"],
        vp=comp["vp"],
        fuente_texto=fuente_inflacion,
        moneda=moneda_cuotas,
        cotizacion=cotizacion_venta,
    )

    tiene_interes = bool(entrada.get("tiene_interes"))
    tna_val = entrada.get("tna")
    contado_usado_f = float(
        contado_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )

    return {
        "resultado": resultado,
        "precio_contado": round(float(contado_orig), 2),
        "contado_usado": contado_usado_f,
        "moneda": moneda_cuotas,
        "cotizacion": float(cotizacion_venta) if cotizacion_venta is not None else None,
        "precio_total_cuotas_nominal": round(precio_total_cuotas, 2),
        "costo_real_cuotas": round(costo_real_total, 2),
        "ahorro_real": ahorro_real_final,
        "porcentaje_ahorro": porcentaje_ahorro_final,
        "monto_cuota": monto_cuota,
        "valor_cuota": monto_cuota,
        "cantidad_cuotas": cant,
        "inflacion_mensual_usada": round(float(inflacion_lista[0]), 4),
        "inflaciones_usadas": [round(float(x), 4) for x in inflacion_lista],
        "fuente_inflacion": fuente_inflacion,
        "extra": float(comp["extra"]),
        "extra_pct": comp["extra_pct"],
        "titulo": txts["titulo"],
        "linea_2": txts["linea_2"],
        "linea_3": txts["linea_3"],
        "linea_billetera": linea_billetera_txt,
        "linea_cotizacion": txts["linea_cotizacion"],
        "detalle_por_mes": comp["detalle_por_mes"],
        "tiene_interes": tiene_interes,
        "tna_usada": float(tna_val) if tiene_interes and tna_val is not None else None,
        "interes_total": round(interes_total, 2) if interes_total is not None else None,
        "precio_total_cuotas_con_interes": (
            round(precio_total_cuotas, 2) if tiene_interes else None
        ),
        "tna_billetera_inversion_usada": tna_bill_usada,
        "saldo_final_inversion": saldo_final_inversion,
        "remanente_vpn": remanente_vpn,
    }
