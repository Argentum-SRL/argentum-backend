# -*- coding: utf-8 -*-
"""
oraculo_perfil.py — Cuentas y textos de referencia del Bloque R ("Tu perfil financiero").

Escrito por Claude el 27/11/2026 a partir de las decisiones de Sebastián
(claude/DECISIONES_R_23-11.md y la decisión A del 27/11: la meta de imprevistos suma en
"Si un mes no entrara plata"), no del código de la app. Solo funciones puras con Decimal,
sin base, sin red y sin fecha real. No se edita: si la app y el oráculo no coinciden, se
corrige la app.
"""
from __future__ import annotations

import unicodedata
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

CERO = Decimal("0")
UNO = Decimal("1")
CIEN = Decimal("100")

MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)

TITULOS = {
    "sobra": "¿Te sobra plata?",
    "bancas": "Si un mes no entrara plata",
    "cuotas": "Lo que ya está atado a cuotas",
    "inflacion": "Contra la inflación",
}

CLAVES_IMPREVISTOS = ("imprevist", "emergenc", "colchon")

HACE = {
    12: "hace un año",
    6: "hace 6 meses",
    3: "hace 3 meses",
}


# ----------------------------------------------------------------------------
# Redondeos y formato
# ----------------------------------------------------------------------------

def redondeo(x: Decimal, moneda: str) -> Decimal:
    """Pesos al mil más cercano; dólares al entero más cercano (mitad hacia arriba)."""
    if moneda == "USD":
        return x.quantize(UNO, rounding=ROUND_HALF_UP)
    return (x / Decimal("1000")).quantize(UNO, rounding=ROUND_HALF_UP) * Decimal("1000")


def redondeo_arriba(x: Decimal, moneda: str) -> Decimal:
    """Pesos al mil de arriba; dólares al entero de arriba."""
    if moneda == "USD":
        return x.quantize(UNO, rounding=ROUND_CEILING)
    return (x / Decimal("1000")).quantize(UNO, rounding=ROUND_CEILING) * Decimal("1000")


def entero(x: Decimal) -> Decimal:
    """Al entero más cercano, mitad hacia arriba."""
    return x.quantize(UNO, rounding=ROUND_HALF_UP)


def piso(x: Decimal) -> int:
    """Parte entera hacia abajo (x >= 0)."""
    return int(x.quantize(UNO, rounding=ROUND_FLOOR))


def m(x: Decimal, moneda: str) -> str:
    """$1.234.567 o US$1.234 (sin decimales; redondea al entero mitad hacia arriba)."""
    valor = entero(x)
    signo = "-" if valor < 0 else ""
    cifras = f"{abs(int(valor)):,}".replace(",", ".")
    simbolo = "US$" if moneda == "USD" else "$"
    return f"{signo}{simbolo}{cifras}"


def pct_entero(num: Decimal, den: Decimal) -> int:
    """Porcentaje entero (mitad hacia arriba) de num sobre den; den > 0."""
    return int(entero(num / den * CIEN))


def mes_txt(anio_mes: str, hoy: date) -> str:
    """'2027-03' -> 'marzo de 2027' (sin el año si es el año de hoy)."""
    anio, mes = int(anio_mes[:4]), int(anio_mes[5:7])
    nombre = MESES[mes - 1]
    return nombre if anio == hoy.year else f"{nombre} de {anio}"


def mes_de_ciclo(inicio: date, fin: date) -> str:
    """Mes del punto medio del ciclo (mismo criterio que Análisis), como 'AAAA-MM'."""
    medio = inicio + (fin - inicio) // 2
    return f"{medio.year}-{medio.month:02d}"


def es_meta_imprevistos(nombre: str) -> bool:
    """La meta cuenta como fondo de imprevistos si su nombre lo dice (sin tildes ni mayúsculas)."""
    limpio = "".join(
        c for c in unicodedata.normalize("NFD", nombre or "")
        if unicodedata.category(c) != "Mn"
    ).lower()
    return any(clave in limpio for clave in CLAVES_IMPREVISTOS)


def mediana(valores: list[Decimal]) -> Decimal:
    orden = sorted(valores)
    n = len(orden)
    medio = n // 2
    if n % 2 == 1:
        return orden[medio]
    return (orden[medio - 1] + orden[medio]) / Decimal("2")


def _fila(clave: str, estado: str, texto: str, notas=None, accion=None) -> dict:
    return {
        "id": clave,
        "titulo": TITULOS[clave],
        "estado": estado,
        "texto": texto,
        "notas": list(notas or []),
        "accion": accion,
    }


# ----------------------------------------------------------------------------
# Fila 1: ¿Te sobra plata? (asesor; desde 3 ciclos terminados con datos)
# ----------------------------------------------------------------------------

def fila_sobra(
    balances: list[Decimal],
    ingresos: list[Decimal],
    moneda: str,
    cobertura: int | None,
    datos_viejos: bool,
) -> dict | None:
    """
    balances e ingresos: uno por cada ciclo terminado CON DATOS de la ventana de 6 (el mismo
    balance e ingreso que muestra Análisis). Respaldo: Financial Health Network, pilar Spend
    ("gastar menos de lo que entra").
    """
    n = len(balances)
    if n < 3:
        return None
    total_ing = sum(ingresos, CERO)
    if total_ing <= CERO:
        return None
    total_bal = sum(balances, CERO)
    s = sum(1 for b in balances if b > CERO)
    rp = redondeo(total_bal / Decimal(n), moneda)
    pct = pct_entero(total_bal, total_ing)

    if rp > CERO:
        pct_txt = "menos del 1%" if pct == 0 else f"{pct}%"
        detalle = f"unos {m(rp, moneda)} por mes ({pct_txt} de lo que entra)."
    elif rp < CERO:
        detalle = f"en promedio te faltaron unos {m(-rp, moneda)} por mes."
    else:
        detalle = "en promedio, lo que entró y lo que salió quedaron parejos."

    if s == n:
        inicio = f"Te sobró los {n} meses: "
    elif s == 0:
        inicio = f"No te sobró en ninguno de los {n} meses: "
    else:
        inicio = f"Te sobró en {s} de {n} meses: "

    carga_incompleta = cobertura is not None and cobertura < 100
    bien = total_bal > CERO and 2 * s > n and not datos_viejos and not carga_incompleta
    notas = []
    if carga_incompleta:
        notas.append("Como puede faltar algo por cargar, puede que te sobre menos.")
    return _fila("sobra", "bien" if bien else "atencion", inicio + detalle, notas)


# ----------------------------------------------------------------------------
# Fila 2: Si un mes no entrara plata (asesor; desde 1 ciclo terminado con datos)
# ----------------------------------------------------------------------------

def factor_cobertura(cobertura: int | None) -> Decimal:
    """Mismo factor que fin de mes y consejos: 100 / max(cobertura, 50) si es menor a 100."""
    if cobertura is None or cobertura >= 100:
        return UNO
    return CIEN / Decimal(max(cobertura, 50))


def _txt_meses(k: int) -> str:
    if k >= 12:
        return "más de un año"
    if k == 1:
        return "1 mes"
    return f"{k} meses"


def _texto_bancas(meses: Decimal) -> str:
    if meses >= Decimal("12"):
        return "Te bancás más de un año."
    e = piso(meses)
    if e >= 2:
        return f"Te bancás {e} meses."
    if e == 1:
        return "Te bancás 1 mes."
    dias = piso(meses * Decimal("30"))
    if dias >= 2:
        return f"Te bancás unos {dias} días."
    if dias == 1:
        return "Te bancás 1 día."
    return "Hoy no tendrías con qué cubrir tus gastos."


def meses_cubiertos(
    plata: Decimal,
    entradas: list[tuple[int, Decimal]] | tuple[tuple[int, Decimal], ...],
    gasto: Decimal,
) -> Decimal:
    """Meses cubiertos con plata inicial y entradas futuras (dias, monto); gasto > 0."""
    saldo = max(CERO, plata)
    if not entradas:
        return saldo / gasto
    mes_dias = Decimal("30")
    t_actual = CERO
    for dias, monto in sorted(entradas, key=lambda par: Decimal(par[0]) / mes_dias):
        t_llegada = Decimal(dias) / mes_dias
        hasta_ahora = t_actual + max(CERO, saldo) / gasto
        if hasta_ahora < t_llegada:
            return hasta_ahora
        saldo = max(CERO, saldo - (t_llegada - t_actual) * gasto)
        t_actual = t_llegada
        saldo = max(CERO, saldo + monto)
    return t_actual + max(CERO, saldo) / gasto


def _notas_bancas(
    metas_imprevistos: Decimal,
    al_instante_inv: Decimal,
    plazos_fijos: Decimal,
    invertido: Decimal,
    cobertura: int | None,
    moneda: str,
) -> list[str]:
    """Arma las notas de la fila bancas en el orden fijo de D-6."""
    notas: list[str] = []
    metas_r = redondeo(max(CERO, metas_imprevistos), moneda)
    if metas_r > CERO:
        notas.append(f"Contando {m(metas_r, moneda)} que apartaste para imprevistos.")
    inst_r = redondeo(max(CERO, al_instante_inv), moneda)
    if inst_r > CERO:
        notas.append(
            f"Contando {m(inst_r, moneda)} de inversiones que podés sacar en el día."
        )
    pf_r = redondeo(max(CERO, plazos_fijos), moneda)
    if pf_r > CERO:
        notas.append(f"Contando {m(pf_r, moneda)} de plazos fijos desde que vencen.")
    inv_r = redondeo(max(CERO, invertido), moneda)
    if inv_r > CERO:
        notas.append(
            f"Sin contar {m(inv_r, moneda)} que tenés invertidos: su valor puede cambiar."
        )
    if factor_cobertura(cobertura) > UNO:
        notas.append(
            "Como puede faltar algo por cargar, calculé tus gastos un poco más altos."
        )
    return notas


def fila_bancas(
    plata_cuentas: Decimal,
    metas_imprevistos: Decimal,
    invertido: Decimal,
    gasto_tipico: Decimal,
    recorte: Decimal,
    cobertura: int | None,
    moneda: str,
    tiene_meta_imprevistos: bool,
    datos_viejos: bool,
    *,
    entradas: tuple[tuple[int, Decimal], ...] = (),
    al_instante_inv: Decimal = CERO,
    plazos_fijos: Decimal = CERO,
) -> dict | None:
    """
    plata_cuentas: cuentas al instante + plazos fijos vencidos (pasados a la moneda).
    metas_imprevistos: plata de las metas de imprevistos (decisión A del 27/11).
    gasto_tipico: mediana del gasto de los ciclos terminados con datos de la ventana.
    recorte: suma de las medianas de los rubros recortables (0 si no hay 3 ciclos).
    Respaldo: 3 a 6 meses de gastos (CFPB; Vanguard).
    """
    gasto = gasto_tipico * factor_cobertura(cobertura)
    if gasto <= CERO:
        return None
    plata = max(CERO, plata_cuentas + max(CERO, metas_imprevistos))
    meses = meses_cubiertos(plata, entradas, gasto)
    texto = _texto_bancas(meses)
    if meses < Decimal("12") and recorte > CERO and gasto - recorte > CERO:
        k = piso(meses_cubiertos(plata, entradas, gasto - recorte))
        if k >= 1 and k > piso(meses):
            texto += f" Recortando lo que no es imprescindible, {_txt_meses(k)}."

    notas = _notas_bancas(
        metas_imprevistos, al_instante_inv, plazos_fijos, invertido, cobertura, moneda
    )

    accion = None
    if meses < Decimal("3") and not tiene_meta_imprevistos:
        accion = {
            "tipo": "crear_meta",
            "texto_boton": "Crear meta",
            "nombre": "Imprevistos",
            "monto": redondeo_arriba(Decimal("3") * gasto, moneda),
            "moneda": moneda,
        }
    bien = meses >= Decimal("3") and not datos_viejos
    return _fila("bancas", "bien" if bien else "atencion", texto, notas, accion)


# ----------------------------------------------------------------------------
# Fila 3: Lo que ya está atado a cuotas (contador; desde el día 1)
# ----------------------------------------------------------------------------

def calcular_cuotas(
    planes: list[dict],
    ciclos: list[tuple[date, date]],
) -> tuple[bool, Decimal, dict | None]:
    """
    planes: [{"nombre": str, "cuotas": [(vencimiento, monto ya pasado a la moneda de la
    tarjeta), ...]}] de las compras de 2 o más cuotas activas.
    ciclos: el ciclo en curso (posición 0) y los siguientes (1 a 36).
    Devuelve (hay_planes, por_mes, baja) con baja = {"mes": "AAAA-MM", "terminados": [...],
    "nuevo": Decimal} o None.
    """
    inicio_actual = ciclos[0][0]
    activos = [p for p in planes if any(f >= inicio_actual for f, _ in p["cuotas"])]
    if not activos:
        return False, CERO, None
    por_mes = CERO
    for p in activos:
        proxima = min((c for c in p["cuotas"] if c[0] >= inicio_actual), key=lambda c: c[0])
        por_mes += proxima[1]
    totales = []
    for ini, fin in ciclos:
        totales.append(sum(
            (monto for p in activos for f, monto in p["cuotas"] if ini <= f <= fin),
            CERO,
        ))
    for k in range(1, len(ciclos)):
        if totales[k] < por_mes:
            ini_k = ciclos[k][0]
            terminados = [
                p["nombre"] for p in activos
                if max(f for f, _ in p["cuotas"]) < ini_k
            ]
            return True, por_mes, {
                "mes": mes_de_ciclo(*ciclos[k]),
                "terminados": terminados,
                "nuevo": totales[k],
            }
    return True, por_mes, None


def texto_baja(baja: dict, moneda: str, hoy: date) -> str:
    mes = mes_txt(baja["mes"], hoy)
    nuevo = entero(baja["nuevo"])
    terminados = baja["terminados"]
    if not terminados:
        return f"En {mes} baja a {m(nuevo, moneda)}."
    if len(terminados) == 1:
        # Una compra sin descripción (nombre vacío o solo espacios) se nombra "una compra".
        nombre = (terminados[0] or "").strip()
        quien = f"«{nombre}»" if nombre else "una compra"
    else:
        quien = f"{len(terminados)} compras"
    if nuevo == CERO:
        return f"En {mes} terminás de pagar {quien} y no te queda nada en cuotas."
    return f"En {mes} terminás de pagar {quien} y baja a {m(nuevo, moneda)}."


def fila_cuotas(
    hay_planes: bool,
    por_mes: Decimal,
    ingreso_ref: Decimal | None,
    baja: dict | None,
    moneda: str,
    hoy: date,
) -> dict:
    """
    ingreso_ref: ingreso habitual (nunca preguntado) en la moneda de la tarjeta, o None.
    Respaldo: relación cuota-ingreso de los bancos argentinos (tope habitual 25%).
    """
    if not hay_planes:
        return _fila("cuotas", "bien", "No tenés compras en cuotas.")
    pm = entero(por_mes)
    notas = []
    if ingreso_ref is not None and ingreso_ref > CERO:
        p = pct_entero(por_mes, ingreso_ref)
        if p == 0:
            texto = f"{m(pm, moneda)} por mes: menos del 1% de lo que entra."
        else:
            texto = f"{m(pm, moneda)} por mes: el {p}% de lo que entra."
        notas.append("Los bancos ponen el límite en el 25%.")
        estado = "bien" if por_mes / ingreso_ref <= Decimal("0.25") else "atencion"
    else:
        texto = f"{m(pm, moneda)} por mes."
        estado = "neutral"
    if baja is not None:
        notas.append(texto_baja(baja, moneda, hoy))
    return _fila("cuotas", estado, texto, notas)


# ----------------------------------------------------------------------------
# Fila 4: Contra la inflación (economista; desde 6 ciclos terminados)
# ----------------------------------------------------------------------------

def _hay(ingresos: list, desde: int) -> bool:
    return all(
        i < len(ingresos) and ingresos[i] is not None and ingresos[i] > CERO
        for i in range(desde, desde + 3)
    )


def fila_inflacion(
    ingresos: list[Decimal | None],
    meses: list[str],
    ipc: dict[str, Decimal],
    hoy: date,
) -> dict | None:
    """
    ingresos[i]: lo que entró en el ciclo terminado i (0 = el más nuevo), todo en pesos
    (dólares al oficial compra del día del cobro), sin aguinaldo; None si el ciclo no tiene
    datos. meses[i]: mes del punto medio de ese ciclo ('AAAA-MM'). Hasta 15 ciclos.
    Respaldo: IPC nivel general del INDEC; mediana de 3 ciclos por punta (robusta a un
    cobro suelto, Leys y otros 2013).
    """
    if not _hay(ingresos, 0):
        return None
    if _hay(ingresos, 12):
        gap = 12
    elif _hay(ingresos, 6):
        gap = 6
    elif _hay(ingresos, 3):
        gap = 3
    else:
        return None
    if not ipc:
        return None
    ultimo = max(ipc)
    mes_a = min(meses[1], ultimo)
    mes_b = meses[gap + 1]
    if mes_a not in ipc or mes_b not in ipc:
        return None
    a = mediana([ingresos[0], ingresos[1], ingresos[2]])
    b = mediana([ingresos[gap], ingresos[gap + 1], ingresos[gap + 2]])
    cambio = (a / b) / (ipc[mes_a] / ipc[mes_b]) - UNO
    p = int(entero(abs(cambio) * CIEN))
    hace = HACE[gap]
    if p == 0:
        texto = f"Lo que te entra hoy compra lo mismo que {hace}."
    elif cambio < CERO:
        texto = f"Lo que te entra hoy compra un {p}% menos que {hace}."
    else:
        texto = f"Lo que te entra hoy compra un {p}% más que {hace}."
    nota = f"Con datos del INDEC hasta {mes_txt(ultimo, hoy)}."
    estado = "bien" if p == 0 or cambio > CERO else "atencion"
    return _fila("inflacion", estado, texto, [nota])


# ----------------------------------------------------------------------------
# La tarjeta entera y el texto para la IA del bot
# ----------------------------------------------------------------------------

def armar(
    sobra: dict | None,
    bancas: dict | None,
    cuotas: dict | None,
    inflacion: dict | None,
    moneda: str,
    datos_viejos: bool,
    dias_sin_cargar: int | None,
) -> dict:
    """Orden fijo de filas; resumen solo con 2 o más filas con estado bien/atencion."""
    filas = [f for f in (sobra, bancas, cuotas, inflacion) if f is not None]
    con_estado = [f for f in filas if f["estado"] in ("bien", "atencion")]
    resumen = None
    if len(con_estado) >= 2:
        bien = sum(1 for f in con_estado if f["estado"] == "bien")
        resumen = f"Venís bien en {bien} de {len(con_estado)}."
    aviso = None
    if filas and datos_viejos and dias_sin_cargar is not None:
        aviso = (
            f"Hace {dias_sin_cargar} días que no cargás movimientos: "
            "estos números pueden no estar al día."
        )
    return {
        "mostrar": bool(filas),
        "moneda": moneda,
        "titulo": "Tu perfil financiero",
        "subtitulo": "Tus últimos 6 meses terminados" if sobra is not None else None,
        "resumen": resumen,
        "aviso": aviso,
        "filas": filas,
    }


def texto_ia(tarjeta: dict) -> str:
    """Lo que recibe la IA del bot (decisión 5A): el mismo resumen que ve la persona."""
    if not tarjeta["mostrar"]:
        return ""
    lineas = ["PERFIL FINANCIERO DEL USUARIO:"]
    if tarjeta["resumen"]:
        lineas.append(tarjeta["resumen"])
    if tarjeta["aviso"]:
        lineas.append(tarjeta["aviso"])
    for f in tarjeta["filas"]:
        partes = [f["texto"], *f["notas"]]
        separador = " " if f["titulo"].endswith("?") else ": "
        lineas.append(f"- {f['titulo']}{separador}" + " ".join(partes))
    return "\n".join(lineas)
