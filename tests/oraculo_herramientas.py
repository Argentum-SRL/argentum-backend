# -*- coding: utf-8 -*-
"""
tests/oraculo_herramientas.py — Cuentas de referencia de las Herramientas (paso fase_v1_herramientas).

Lo escribió Claude a partir de las DECISIONES de T1, T2 y V1 (no a partir del código de la app),
con aritmética exacta (fracciones) y redondeo al final. Sirve para comparar miles de casos contra
la app. NO SE EDITA: si un caso no coincide, el que se revisa es el código de la app (o se frena).
No importa nada de app/.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, localcontext
from fractions import Fraction
from typing import Sequence

CENT = Decimal("0.01")
ORDEN_PERMITIRSE = {"no_alcanza": 0, "ahorros": 1, "justo": 2, "bien": 3}
ORDEN_CONVENIENCIA = {"conviene_contado": 0, "indiferente": 1, "conviene_cuotas": 2}


# ---------------------------------------------------------------- utilidades
def F(x) -> Fraction:
    """Convierte a fracción exacta (los float pasan por str, como hace la app)."""
    if isinstance(x, Fraction):
        return x
    if isinstance(x, float):
        return Fraction(Decimal(str(x)))
    return Fraction(Decimal(str(x)))


def q(x, paso: str = "0.01") -> Decimal:
    """Redondeo comercial (mitad hacia arriba) de una fracción exacta."""
    fr = F(x)
    # división con precisión alta para no perder la mitad
    with localcontext() as ctx:
        ctx.prec = 60
        d = Decimal(fr.numerator) / Decimal(fr.denominator)
        return d.quantize(Decimal(paso), rounding=ROUND_HALF_UP)


def redondear_mil(x) -> Decimal:
    """Al múltiplo de 1.000 más cercano, mitad hacia arriba."""
    return q(F(x) / 1000, "1") * 1000


def piso(x) -> int:
    fr = F(x)
    return fr.numerator // fr.denominator


def techo(x) -> int:
    fr = F(x)
    return -((-fr.numerator) // fr.denominator)


def fmt(monto, moneda: str = "ARS", con_decimales: bool | None = None) -> str:
    """Formato argentino: $1.234,56 / US$1.234; sin decimales si es entero."""
    d = q(monto)
    signo = "-" if d < 0 else ""
    d = abs(d)
    simbolo = "US$" if moneda == "USD" else "$"
    if con_decimales is False:
        entero = q(d, "1")
        txt = f"{int(entero):,}".replace(",", ".")
    elif con_decimales is True or d % 1 != 0:
        ent = int(d)
        dec = int((d - ent) * 100)
        txt = f"{ent:,}".replace(",", ".") + f",{dec:02d}"
    else:
        txt = f"{int(d):,}".replace(",", ".")
    return f"{signo}{simbolo}{txt}"


# ---------------------------------------------------------------- cuotas
def cuota_francesa(precio, cantidad: int, tna) -> Decimal:
    """Cuota del sistema francés con tasa mensual = TNA / 100 / 12, redondeada al centavo."""
    p = F(precio)
    i = F(tna) / 100 / 12
    if i == 0:
        return q(p / cantidad)
    pot = (1 + i) ** cantidad
    return q(p * i * pot / (pot - 1))


def valor_presente(valor_cuota, cantidad: int, inflacion: Sequence) -> Fraction:
    """Suma de cada cuota dividida por el producto de las inflaciones hasta su mes.
    Si la lista es más corta, se repite el último valor."""
    c = F(valor_cuota)
    total = Fraction(0)
    factor = Fraction(1)
    for k in range(cantidad):
        inf_k = inflacion[k] if k < len(inflacion) else inflacion[-1]
        factor *= 1 + F(inf_k) / 100
        total += c / factor
    return total


def comparar(precio_contado, cantidad: int, valor_cuota, inflacion: Sequence) -> dict:
    """D-T2.1: total, vp, extra, extra_pct y resultado (umbral de indiferencia 1%)."""
    contado = F(precio_contado)
    total = q(F(valor_cuota) * cantidad)
    vp = q(valor_presente(valor_cuota, cantidad, inflacion))
    diferencia = q(contado - F(vp))
    ratio = abs(F(diferencia)) / contado
    if ratio < Fraction(1, 100):
        resultado = "indiferente"
    elif diferencia > 0:
        resultado = "conviene_cuotas"
    else:
        resultado = "conviene_contado"
    # V1: diferencia que es solo redondeo de las cuotas (hasta 1 centavo por cuota) = lo mismo
    if abs(F(total) - contado) <= Fraction(cantidad, 100):
        total = q(contado)
    extra = q(F(total) - contado)
    extra_pct = int(q(F(extra) / contado * 100, "1"))
    return {
        "total": total,
        "vp": vp,
        "extra": extra,
        "extra_pct": extra_pct,
        "resultado": resultado,
        "diferencia_real": diferencia,
    }


def textos_conveniencia(resultado, cantidad, valor_cuota, total, extra, extra_pct, vp,
                        fuente_texto, moneda: str = "ARS", cotizacion=None) -> dict:
    """D-T2.3 más las decisiones de dólares de V1 (opción B del 23/11)."""
    titulo = {
        "conviene_cuotas": "Te conviene en cuotas.",
        "conviene_contado": "Te conviene de contado.",
    }.get(resultado, "Da casi lo mismo.")
    c = fmt(q(valor_cuota), moneda)
    t = fmt(total, moneda)
    e = F(extra)
    if e > 0:
        pct = "menos del 1%" if extra_pct == 0 else f"{extra_pct}%"
        l2 = f"{cantidad} cuotas de {c} son {t}: {fmt(extra, moneda)} más que de contado ({pct})."
    elif e == 0:
        l2 = f"{cantidad} cuotas de {c} son {t}, lo mismo que de contado."
    else:
        l2 = f"{cantidad} cuotas de {c} son {t}: {fmt(-e, moneda)} menos que de contado."
    if moneda == "USD":
        l3 = "En dólares no hay inflación que achique las cuotas."
    else:
        l3 = f"Con {fuente_texto}, en plata de hoy son unos {fmt(redondear_mil(vp), 'ARS', False)}."
    salida = {"titulo": titulo, "linea_2": l2, "linea_3": l3, "linea_cotizacion": None}
    if cotizacion is not None:
        salida["linea_cotizacion"] = f"Lo calculé con el dólar oficial de hoy ({fmt(cotizacion, 'ARS')})."
    return salida


def valor_cuota_de_entrada(precio_contado, cantidad: int, valor_cuota=None, sin_interes=False,
                           precio_total_cuotas=None, tna=None):
    """Orden de D-T2.2: valor de la cuota > sin interés > tasa > total en cuotas."""
    if valor_cuota is not None:
        return F(valor_cuota)
    if sin_interes:
        base = precio_total_cuotas if precio_total_cuotas is not None else precio_contado
        return F(q(F(base) / cantidad))
    if tna is not None:
        return F(cuota_francesa(precio_contado, cantidad, tna))
    return F(precio_total_cuotas) / cantidad


def conveniencia_completa(precio_contado, cantidad: int, inflacion: Sequence, fuente_texto: str,
                          moneda_contado: str = "ARS", moneda_cuotas: str = "ARS",
                          valor_cuota=None, sin_interes=False, precio_total_cuotas=None,
                          tna=None, venta=None) -> dict:
    """
    V1, dólares opción B: se trabaja en la moneda de las cuotas.
    - Cuotas en pesos: el contado en dólares se pasa a pesos con el oficial venta (al centavo)
      y se descuenta con la inflación de la lista.
    - Cuotas en dólares: el contado en pesos se pasa a dólares dividiendo por el oficial venta
      (al centavo) y la inflación es 0 (vp = total).
    - Sin interés con contado en otra moneda: la cuota sale del contado ya pasado.
    - Si hay que pasar de moneda y venta es None: {"error": "sin_cotizacion"}.
    """
    cotizacion = None
    contado = F(precio_contado)
    if moneda_contado != moneda_cuotas:
        if venta is None:
            return {"error": "sin_cotizacion"}
        cotizacion = F(venta)
        if moneda_contado == "USD":
            contado = F(q(contado * cotizacion))
        else:
            contado = F(q(contado / cotizacion))
    cuota = valor_cuota_de_entrada(contado, cantidad, valor_cuota, sin_interes,
                                   precio_total_cuotas, tna)
    inf = [0] if moneda_cuotas == "USD" else list(inflacion)
    comp = comparar(contado, cantidad, cuota, inf)
    comp["contado_usado"] = q(contado)
    comp["valor_cuota"] = q(cuota)
    comp["moneda"] = moneda_cuotas
    comp["textos"] = textos_conveniencia(
        comp["resultado"], cantidad, cuota, comp["total"], comp["extra"], comp["extra_pct"],
        comp["vp"], fuente_texto, moneda_cuotas,
        venta if cotizacion is not None else None,
    )
    return comp


# ---------------------------------------------------------------- ¿me lo puedo permitir?
def sobrante_prudente(netos: Sequence):
    """D-T1.1: promedio de los 3 netos más chicos; con menos de 3, None."""
    if len(netos) < 3:
        return None
    chicos = sorted(F(n) for n in netos)[:3]
    return q(sum(chicos) / 3)


def plata_de_cuentas(finales, libre, dolares_en_pesos=0) -> Decimal:
    """D-T1.2: el final más bajo (o lo libre) sin bajar de 0, más los dólares de uso diario."""
    base = min(F(f) for f in finales) if finales else F(libre)
    return q(max(Fraction(0), base) + max(Fraction(0), F(dolares_en_pesos)))


def _m(margenes, k):
    if not margenes:
        return Fraction(0)
    return F(margenes[k]) if k < len(margenes) else F(margenes[-1])


def evaluar_cuotas_cuentas(cuotas, margenes, colchon, B, ahorros) -> dict:
    """D-T1.3 (cuotas)."""
    n = len(cuotas)
    r = [_m(margenes, k) - F(cuotas[k]) for k in range(n)]
    out = {"resultado": "justo", "deficit": Decimal("0"), "meses_deficit": 0,
           "uso_mensual": Decimal("0"), "falta": Decimal("0")}
    if colchon is not None and all(x >= F(colchon) for x in r) and min(r) >= 1:
        out["resultado"] = "bien"
        return out
    if all(x >= 0 for x in r):
        return out
    falt = [F(cuotas[k]) - max(Fraction(0), _m(margenes, k)) for k in range(n)]
    deficit = sum((max(Fraction(0), f) for f in falt), Fraction(0))
    meses = sum(1 for f in falt if f > 0)
    out["deficit"] = q(deficit)
    out["meses_deficit"] = meses
    if deficit <= F(B):
        if meses > 0:
            out["uso_mensual"] = redondear_mil(deficit / meses)
    elif deficit <= F(B) + F(ahorros):
        out["resultado"] = "ahorros"
        out["falta"] = q(deficit - F(B))
    else:
        out["resultado"] = "no_alcanza"
        out["falta"] = q(deficit - F(B) - F(ahorros))
    return out


def evaluar_mensual_cuentas(precio, margenes, colchon, B, ahorros) -> dict:
    """D-T1.3 (todos los meses)."""
    r = [F(m) - F(precio) for m in margenes]
    out = {"resultado": "justo", "deficit_mensual": Decimal("0"), "meses_cuentas": 0,
           "meses_total": 0}
    if colchon is not None and r and all(x >= F(colchon) for x in r) and min(r) >= 1:
        out["resultado"] = "bien"
        return out
    if all(x >= 0 for x in r):
        return out
    primeros = [F(precio) - max(Fraction(0), F(m)) for m in margenes[:12]]
    dm = max((max(Fraction(0), f) for f in primeros), default=Fraction(0))
    if dm <= 0:
        return out
    mc = piso(F(B) / dm)
    mt = piso((F(B) + F(ahorros)) / dm)
    out.update({"deficit_mensual": q(dm), "meses_cuentas": mc, "meses_total": mt})
    if mc >= 12:
        out["resultado"] = "justo"
    elif mt >= 12:
        out["resultado"] = "ahorros"
    else:
        out["resultado"] = "no_alcanza"
    return out


def piso_por_contado(res_cuotas: str, res_contado: str, tiene_interes: bool) -> str:
    """Sin interés: si de contado entra, en cuotas nunca puede dar ahorros ni no_alcanza."""
    if not tiene_interes and res_contado in ("bien", "justo") and res_cuotas in ("ahorros", "no_alcanza"):
        return "justo"
    return res_cuotas


def meses_para_juntar(falta_bruta, sobrante):
    """D-T1d: techo(falta / sobrante) si está entre 1 y 36; si no, None."""
    if sobrante is None or F(sobrante) <= 0 or F(falta_bruta) <= 0:
        return None
    m = techo(F(falta_bruta) / F(sobrante))
    return m if 1 <= m <= 36 else None


def con_billetera(precio_contado, cantidad: int, valor_cuota, tna_billetera, inflacion) -> dict:
    """
    Opción "Si dejás la plata invertida" (solo cuotas en pesos): la plata del contado rinde
    TNA/12 por mes y de ahí sale cada cuota. Lo que queda al final, en plata de hoy, decide:
    menos de 1% del contado = indiferente; positivo = conviene en cuotas; si no, contado.
    """
    r = F(tna_billetera) / 100 / 12
    s = F(precio_contado)
    for _ in range(cantidad):
        s = s * (1 + r) - F(valor_cuota)
    factor = Fraction(1)
    for k in range(cantidad):
        inf_k = inflacion[k] if k < len(inflacion) else inflacion[-1]
        factor *= 1 + F(inf_k) / 100
    remanente = s / factor
    pct = abs(remanente) / F(precio_contado) * 100
    if q(pct) < 1:
        resultado = "indiferente"
    elif s > 0:
        resultado = "conviene_cuotas"
    else:
        resultado = "conviene_contado"
    return {"saldo_final_inversion": q(s), "remanente_vpn": q(remanente), "resultado": resultado}


def linea_billetera(remanente_vpn) -> str:
    """V1: línea que explica el resultado cuando se usó "Si dejás la plata invertida"."""
    r = F(remanente_vpn)
    if r >= 0:
        return (f"Dejando la plata rindiendo mientras pagás, te sobran unos "
                f"{fmt(redondear_mil(r), 'ARS', False)} en plata de hoy.")
    return (f"Aun dejando la plata rindiendo mientras pagás, te faltan unos "
            f"{fmt(redondear_mil(-r), 'ARS', False)} en plata de hoy.")
