"""
Vocabulario, limpieza, corrección de tipeo y lector de formas de cobro (sueldos S5).

Sin base ni IA. Reexportado por cobros_texto_wpp.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
import unicodedata
from typing import Any

from app.routers.whatsapp.deudas_texto_wpp import _RX_MONTO
from app.services.cobros_textos_service import texto_de_cobro

LARGO_MAXIMO = 120


@dataclass
class FormaLeida:
    """Forma y fecha de cobro entendida del texto de la persona."""

    forma: str
    regla: str | None = None
    ajuste: str | None = None
    desde_dia: int | None = None
    hasta_dia: int | None = None
    dia_semana: int | None = None
    nombre: str | None = None
    moneda: str | None = None


@dataclass
class PedidoCobro:
    """Pedido de cobro entendido por el lector determinístico."""

    accion: str
    forma: FormaLeida | None = None
    formas: list[FormaLeida] | None = None
    monto: Decimal | None = None
    moneda: str | None = None
    fecha: date | None = None
    concepto: str | None = None
    cuantos: int | None = None
    dia: int | None = None
    cambio: bool = False
    texto_monto: str | None = None
    resto: bool = False


_ERRORES_FIJOS: dict[str, str] = {
    "abil": "habil",
    "avil": "habil",
    "havil": "habil",
    "ultmo": "ultimo",
    "vierne": "viernes",
    "cobor": "cobro",
    "cuado": "cuando",
    "cuadno": "cuando",
    "kuando": "cuando",
    "cobrro": "cobro",
    "deposiraton": "depositaron",
    "jubilasion": "jubilacion",
    "trabjo": "trabajo",
    "todabia": "todavia",
    "quinsena": "quincena",
    "qincena": "quincena",
    "fehca": "fecha",
    "fecah": "fecha",
    "travajo": "trabajo",
    "aranque": "arranque",
}

_CLAVES_TIPEO: tuple[str, ...] = (
    "quincena", "quincenal", "semanal", "mensual", "semana", "semanas",
    "viernes", "jueves", "miercoles", "martes", "sabado", "sabados",
    "domingo", "domingos", "cuando", "cuanto", "cuantos", "todavia",
    "ultimo", "ultima", "primer", "primero", "primera", "cuarto", "quinto",
    "siguiente", "anterior", "feriado", "sueldo", "salario", "jubilacion",
    "pension", "asignacion", "aguinaldo", "honorarios", "alquiler",
    "adelanto", "trabajo", "trabajos", "laburo", "laburos", "depositan",
    "depositaron", "acreditan", "acreditaron", "atrasaron", "atrasados",
    "cambie", "renuncie", "echaron", "despidieron", "rajaron", "termino",
    "arranque", "arranca", "empiece", "empieza", "siempre", "principio",
    "principios", "mediados", "changa", "changas", "jornal", "jornalero",
    "salteado", "cualquier", "faltan", "proximo", "proxima", "segundo",
    "tercero", "ninguno",
)

# Palabras válidas que nunca deben tocarse al corregir errores de tipeo
_VOCABULARIO: frozenset[str] = frozenset(_CLAVES_TIPEO) | frozenset({
    "cobro", "cobre", "cobra", "cobrar", "cobraron", "cobras", "cobran",
    "cobraste", "cobrando", "pago", "pague", "pagan", "pagaron", "pagar",
    "paga", "pagas", "pagando", "pagado", "pueden", "puede", "puedo",
    "quiero", "quiere", "queria", "decirte", "cuento", "aviso", "comento",
    "buenas", "bueno", "nomas", "gracias", "favor", "porfa", "viste",
    "ahora", "suelo", "nunca", "donde", "lugares", "lados", "veces",
    "tercer", "sexto", "septimo", "octavo", "noveno", "decimo", "habil",
    "habiles", "lunes", "quince", "catorce", "siete", "veinte", "treinta",
    "tengo", "tener", "hacer", "deben", "deber", "dieron", "media", "medio",
    "parte", "mitad", "cuenta", "mismo", "misma", "otros", "otras", "quede",
    "perdi", "dejar", "deje", "saque", "pedi", "sabes", "decis", "decime",
    "entra", "entro", "entran", "cayo", "caen", "cambio", "estan", "fueron",
    "menos", "antes", "despues", "desde", "hasta", "entre", "todos", "todas",
    "fecha", "meses", "mucho", "queda", "quedan", "viene", "manana", "pasado",
    "gaste", "gasto", "compra", "compre", "cuota", "cuotas", "cliente",
    "clientes", "intereses", "taller", "entregar", "propina", "revertido",
    "hermano", "senora", "limpia", "precio", "corte", "clase", "viaje",
    "horas", "pesos", "dolares", "lucas", "palos", "millon", "millones",
    "cuentas", "banco", "plata", "guita", "super", "descuento", "kiosco",
    "nafta", "depto", "enero", "febrero", "marzo", "abril", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre", "prestamo",
    "tarjeta", "almuerzo", "efectivo", "galicia", "mercado", "santander",
    "brubank", "naranja", "sueldos", "cobros", "empleos", "empleo", "atraso",
    "universal", "adelantaron", "sena", "senia", "alguno", "ninguna",
    "estoy", "estaba", "dije", "salio", "exacto", "netos", "limpios",
    "total", "aprox", "pinta", "pasan", "paso", "pase", "sigue", "finde",
    "posterior", "fijos", "fijas", "salarios", "ciento", "cientos",
    "doscientos", "doscientas", "trescientos", "trescientas", "cuatrocientos",
    "cuatrocientas", "quinientos", "quinientas", "seiscientos", "seiscientas",
    "setecientos", "setecientas", "ochocientos", "ochocientas", "novecientos",
    "novecientas", "cincuenta", "cuarenta", "sesenta", "setenta", "ochenta",
    "noventa", "veintiuno", "veintidos", "veintitres", "veinticuatro",
    "veinticinco", "veintiseis", "veintisiete", "veintiocho", "veintinueve",
    "dieciseis", "diecisiete", "dieciocho", "diecinueve", "trece", "cuatro",
    "cinco", "nueve", "mira", "jornalera", "trabaja", "labura", "adelante",
    "volver", "vuelve", "arriba", "abajo", "tarde", "luego", "vence",
    "vencio", "tocar", "toca", "toco", "casi", "unos", "unas", "eran",
    "igual", "salvo", "solo", "sola", "solos", "solas", "poco", "nada",
    "todo", "toda", "algo", "alguien", "nadie", "quien", "quienes", "como",
    "cual", "cuales", "porque", "para", "sobre", "bajo", "contra", "hacia",
    "segun", "durante", "cerca", "lejos", "dentro", "fuera", "junto",
    "aparte", "ademas", "tampoco", "tambien", "aunque", "mientras", "apenas",
    "recien", "pronto", "jamas", "seguro", "claro", "obvio", "cierto",
    "verdad", "buena", "malo", "mala", "mejor", "peor", "mayor", "menor",
    "grande", "chico", "chica", "nuevo", "nueva", "viejo", "vieja", "largo",
    "corto", "alto", "libre", "libres", "pagos", "venta", "ventas", "gastos",
    "ingresos", "saldo", "saldos", "autos", "casas", "cosas", "gente",
    "amigo", "amiga", "padre", "madre", "hijos", "hijas", "esposa", "marido",
    "novio", "novia", "jefe", "jefa", "socio", "socia", "dueno", "vecino",
    "sesion", "consulta", "turno", "servicio", "visita", "arreglo", "metro",
    "kilo", "unidad", "jornada", "obra", "clases", "viajes", "cortes",
    "turnos", "sesiones", "consultas", "visitas", "arreglos", "metros",
    "kilos", "unidades", "jornadas", "obras", "beca", "plan", "planes",
    "becas", "comision", "bono", "premio", "extra", "viatico", "reintegro",
    "devolucion", "subsidio", "ayuda", "cupon", "voucher", "orden", "ticket",
    "factura", "recibo", "boleta", "cheque", "debito", "credito", "resumen",
    "bancos", "cajero", "dolar", "euros", "reales", "cripto", "plazo",
    "fondo", "meta", "metas", "ahorro", "deuda", "deudas", "prestamos",
    "creditos", "alquileres", "compra", "coto", "carrefour", "jumbo",
    "farmacia", "comida", "falta", "faltaba", "faltaron", "primeros",
    "primeras", "ultimos", "ultimas", "segunda", "tercera", "cuartos",
    "hermana", "trabaje", "trabajan", "cambia", "cambias", "renuncia",
    "termina", "terminar", "sueldito", "resto", "comience", "comienza",
    "demoraron", "retrasaron", "retraso", "demora",
})

_CONCEPTOS: dict[str, str | None] = {
    "sueldo": "Sueldo",
    "salario": "Sueldo",
    "quincena": None,
    "semana": None,
    "mes": None,
    "jornal": None,
    "jubi": "Jubilación",
    "jubilacion": "Jubilación",
    "pension": "Pensión",
    "asignacion": "Asignación",
    "asignacion universal": "Asignación",
    "auh": "Asignación",
    "aguinaldo": "Aguinaldo",
    "honorarios": "Honorarios",
    "alquiler": "Alquiler",
    "beca": "Beca",
    "plan": "Plan",
}

RX_CONCEPTO = (
    r"(?:asignacion universal|jubilacion|asignacion|aguinaldo|honorarios|"
    r"quincena|alquiler|salario|pension|sueldo|semana|jornal|jubi|beca|plan|auh|mes)"
)

_DIAS_SEMANA: dict[str, int] = {
    "lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3,
    "viernes": 4, "sabado": 5, "sabados": 5, "domingo": 6, "domingos": 6,
}

_RX_DIA_SEM = r"(?:lunes|martes|miercoles|jueves|viernes|sabados?|domingos?)"

_DIAS_PALABRAS: dict[str, int] = {
    "primero": 1, "1ro": 1, "1ero": 1, "uno": 1, "dos": 2, "tres": 3,
    "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9,
    "diez": 10, "once": 11, "doce": 12, "trece": 13, "catorce": 14,
    "quince": 15, "dieciseis": 16, "diecisiete": 17, "dieciocho": 18,
    "diecinueve": 19, "veinte": 20, "veintiuno": 21, "veintidos": 22,
    "veintitres": 23, "veinticuatro": 24, "veinticinco": 25, "veintiseis": 26,
    "veintisiete": 27, "veintiocho": 28, "veintinueve": 29, "treinta": 30,
}

RX_DIA_TOK = (
    r"(?:\d{1,2}|primero|1ro|1ero|uno|dos|tres|cuatro|cinco|seis|siete|ocho|"
    r"nueve|diez|once|doce|trece|catorce|quince|dieciseis|diecisiete|"
    r"dieciocho|diecinueve|veinte|veintiuno|veintidos|veintitres|"
    r"veinticuatro|veinticinco|veintiseis|veintisiete|veintiocho|"
    r"veintinueve|treinta)"
)

_ORDINAL_HABIL: dict[str, int] = {
    "1": 1, "1ro": 1, "1ero": 1, "primer": 1, "primero": 1,
    "2": 2, "2do": 2, "segundo": 2,
    "3": 3, "3ro": 3, "3ero": 3, "tercer": 3, "tercero": 3,
    "4": 4, "4to": 4, "cuarto": 4,
    "5": 5, "5to": 5, "quinto": 5,
    "6": 6, "6to": 6, "sexto": 6,
    "7": 7, "7mo": 7, "septimo": 7,
    "8": 8, "8vo": 8, "octavo": 8,
    "9": 9, "9no": 9, "noveno": 9,
    "10": 10, "10mo": 10, "decimo": 10,
}

_RX_ORDINAL = "|".join(sorted(_ORDINAL_HABIL, key=len, reverse=True))

_MULETILLAS_INICIO: tuple[str, ...] = (
    "queria decirte", "te cuento", "te aviso", "te comento", "es que", "a mi",
    "buenas", "bueno", "hola", "mira", "pero", "che", "ojo", "ey", "ah",
    "yo", "y", "por fin", "al fin", "disculpa", "una pregunta", "una consulta",
    "solo", "solamente",
)

_MULETILLAS_FIN: tuple[str, ...] = (
    "por favor", "gracias", "jajaja", "porfa", "nomas", "viste", "jaja",
    "che", "eh",
)


def _sin_tildes(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )


def _a_un_cambio(a: str, b: str) -> bool:
    """True si a y b están a una edición (alta, baja, reemplazo o transposición)."""
    la, lb = len(a), len(b)
    if abs(la - lb) > 1 or a == b:
        return False
    if la == lb:
        diffs = [i for i in range(la) if a[i] != b[i]]
        if len(diffs) == 1:
            return True
        if len(diffs) == 2:
            i, j = diffs
            return j == i + 1 and a[i] == b[j] and a[j] == b[i]
        return False
    corta, larga = (a, b) if la < lb else (b, a)
    i = 0
    while i < len(corta) and corta[i] == larga[i]:
        i += 1
    return corta[i:] == larga[i + 1:]


def _corregir_palabra(tok: str) -> str:
    if not tok.isalpha():
        return tok
    if tok in _ERRORES_FIJOS:
        return _ERRORES_FIJOS[tok]
    if len(tok) < 5 or tok in _VOCABULARIO:
        return tok
    cands = [k for k in _CLAVES_TIPEO if _a_un_cambio(tok, k)]
    return cands[0] if len(cands) == 1 else tok


def limpiar(texto: str, quitar_muletillas: bool = True) -> str:
    """Limpia tildes, signos, errores de tipeo y muletillas de inicio y fin."""
    s = _sin_tildes(texto).lower()
    s = s.replace("º", "").replace("°", "").replace("ª", "")
    s = re.sub(r"[¿?¡!;:()]", " ", s)
    s = re.sub(r"(?<!\d)[.,]|[.,](?!\d)", " ", s)
    s = re.sub(r"([a-z])\1{2,}", r"\1", s)  # "cobreee" -> "cobre"
    s = " ".join(_corregir_palabra(t) for t in s.split())
    s = re.sub(r"\bpa\b", "para", s)
    if not quitar_muletillas:
        return s
    cambio = True
    while cambio and s:
        cambio = False
        for m in _MULETILLAS_INICIO:
            if s.startswith(m + " "):
                s = s[len(m) + 1:].strip()
                cambio = True
                break
        if not cambio and s.startswith("que ") and not s.startswith(("que dia ", "que dias ")):
            s = s[4:].strip()
            cambio = True
    cambio = True
    while cambio and s:
        cambio = False
        for m in _MULETILLAS_FIN:
            if s.endswith(" " + m):
                s = s[:-(len(m) + 1)].strip()
                cambio = True
                break
    return s


# "quincena", "semana" o "mes" no dicen de qué cobro habla
_ARTICULOS: dict[str, str] = {
    "Jubilación": "la", "Pensión": "la", "Asignación": "la", "Beca": "la", "Honorarios": "los",
}
_OTROS_CONCEPTOS: tuple[str, ...] = tuple(
    sorted({n for n in _CONCEPTOS.values() if n and n != "Sueldo"})
)


def concepto_con_articulo(concepto: str) -> str:
    """'Alquiler' -> 'el alquiler'; 'Honorarios' -> 'los honorarios'."""
    return f"{_ARTICULOS.get(concepto, 'el')} {concepto.lower()}"


def nombra_concepto(nombre: str | None, concepto: str) -> bool:
    """True si el nombre de un cobro habla de ese concepto ("Alquileres", "Jubilación o pensión")."""
    raiz = _sin_tildes(concepto).lower()
    palabras = re.findall(r"[a-z]+", _sin_tildes(nombre or "").lower())
    formas = {raiz, "jubi"} if concepto == "Jubilación" else {raiz}
    if concepto == "Asignación":
        formas.add("auh")
    return any(p == f or (f != "jubi" and p in (f + "s", f + "es")) for p in palabras for f in formas)


def nombra_otro_concepto(nombre: str | None) -> bool:
    """True si ese cobro es uno que no es un sueldo: jubilación, alquiler, beca."""
    return any(nombra_concepto(nombre, c) for c in _OTROS_CONCEPTOS)


def concepto_en(limpio: str) -> str | None:
    """El cobro que nombra un texto ya limpio, o None."""
    for m in re.finditer(rf"\b{RX_CONCEPTO}\b", limpio):
        nombre = nombre_concepto(m.group(0))
        if nombre is not None:
            return nombre
    return None


def nombre_concepto(raw: str | None) -> str | None:
    if not raw:
        return None
    return _CONCEPTOS.get(raw.strip())


def dia_num(tok: str) -> int | None:
    t = tok.strip()
    if t.isdigit():
        n = int(t)
        return n if 1 <= n <= 31 else None
    return _DIAS_PALABRAS.get(t)


def frase_forma(forma: Any) -> str:
    """Devuelve la descripción de la forma lista para usar dentro de una frase."""
    base = texto_de_cobro(
        forma.forma,
        regla=forma.regla,
        ajuste=forma.ajuste,
        desde_dia=forma.desde_dia,
        hasta_dia=forma.hasta_dia,
        dia_semana=forma.dia_semana,
    )
    if not base:
        return ""
    baja = base[0].lower() + base[1:]
    if base.startswith(("Último", "Primer")) or base[0].isdigit():
        return "el " + baja
    return baja


def _parsear_expresion_forma(expr: str) -> FormaLeida | None:
    """Interpreta solo la parte temporal/modal de una forma de cobro (fullmatch)."""
    if not expr:
        return None

    m = re.fullmatch(
        rf"(?:del |entre el |desde el )?(?P<d1>{RX_DIA_TOK}) "
        rf"(?:al|y el|y|hasta el|a) (?P<d2>{RX_DIA_TOK})(?: de cada mes| del mes)?",
        expr,
    )
    # "15 y 30" son dos días de cobro, no un rango
    if m and (expr.startswith(("del ", "entre ", "desde ")) or " al " in expr):
        d1, d2 = dia_num(m.group("d1")), dia_num(m.group("d2"))
        if d1 is not None and d2 is not None and d1 != d2:
            return FormaLeida(forma="mes", desde_dia=d1, hasta_dia=d2)
        return None

    if re.fullmatch(
        r"(?:(?:a )?principios?(?: de mes)?|"
        r"(?:(?:en |dentro de )?los )?primeros dias(?: habiles)?(?: del mes)?)",
        expr,
    ):
        return FormaLeida(forma="mes", desde_dia=1, hasta_dia=10)

    if re.fullmatch(r"(?:a )?(?:mitad de mes|mediados(?: de mes)?)", expr):
        return FormaLeida(forma="mes", desde_dia=10, hasta_dia=20)

    m = re.fullmatch(
        rf"(?:(?:en |dentro de )?los )?primeros (?P<n>{RX_DIA_TOK}) dias habiles(?: del mes)?", expr
    )
    if m:
        n = dia_num(m.group("n"))
        return FormaLeida(forma="mes", regla=f"dia_habil_{n}") if n and 2 <= n <= 10 else None

    m = re.fullmatch(rf"(?:los )?primeros (?P<n>{RX_DIA_TOK}) dias(?: del mes)?", expr)
    if m:
        n = dia_num(m.group("n"))
        if n is not None and 2 <= n <= 20:
            return FormaLeida(forma="mes", desde_dia=1, hasta_dia=n)
        return None

    if re.fullmatch(
        r"(?:el )?ultimo (?:dia )?habil(?: del mes)?|a (?:fin|fines) de mes|fin de mes|(?:el )?ultimo dia(?: del mes)?",
        expr,
    ):
        return FormaLeida(forma="mes", regla="ultimo_dia_habil")

    if re.fullmatch(r"(?:el )?ultimo viernes(?: del mes)?", expr):
        return FormaLeida(forma="mes", regla="ultimo_viernes")

    m = re.fullmatch(rf"(?:el )?(?P<ord>{_RX_ORDINAL}) (?:dia )?habil(?: del mes)?", expr)
    if m:
        n = _ORDINAL_HABIL[m.group("ord")]
        return FormaLeida(
            forma="mes",
            regla="primer_dia_habil" if n == 1 else f"dia_habil_{n}",
        )

    if re.fullmatch(
        r"(?:por quincena|quincenal|quincenalmente|cada 15 dias|cada quince dias|"
        r"(?:dos|2) veces (?:por|al) mes|cada quincena|(?:la )?quincena)",
        expr,
    ):
        return FormaLeida(forma="quincena")

    m = re.fullmatch(
        rf"(?:(?:la quincena |por quincena )?(?:(?:el|los|los dias) )?(?P<d1>{RX_DIA_TOK}) "
        rf"y (?:el |los )?(?P<d2>{RX_DIA_TOK})(?: de cada mes| del mes)?)",
        expr,
    )
    if m:
        d1, d2 = dia_num(m.group("d1")), dia_num(m.group("d2"))
        if d1 is not None and d2 is not None and d1 != d2:
            return FormaLeida(forma="quincena", desde_dia=d1, hasta_dia=d2)
        return None

    rx_ant = (
        r"(?:o (?:el )?(?:dia )?habil anterior|o antes|"
        r"si cae (?:feriado|finde|fin de semana|sabado|domingo) "
        r"(?:el )?(?:dia )?(?:habil )?(?:antes|anterior))"
    )
    rx_post = (
        r"(?:o (?:el )?(?:siguiente dia habil|dia habil siguiente|habil siguiente|"
        r"proximo dia habil)|si cae (?:feriado|finde|fin de semana|sabado|domingo) "
        r"(?:el )?(?:dia )?(?:habil )?(?:siguiente|despues))"
    )
    m = re.fullmatch(
        rf"(?:el|los|los dias|todos los|el dia|dia) (?P<d>{RX_DIA_TOK})"
        rf"(?: de cada mes| del mes| de todos los meses)?"
        rf"(?: (?P<aj>{rx_ant}|{rx_post}))?",
        expr,
    )
    if m:
        d = dia_num(m.group("d"))
        if d is None:
            return None
        aj_raw = m.group("aj")
        ajuste = None
        if aj_raw:
            ajuste = (
                "anterior"
                if any(w in aj_raw for w in ("anterior", "antes"))
                else "posterior"
            )
        return FormaLeida(forma="mes", regla=str(d), ajuste=ajuste)

    if re.fullmatch(
        r"(?:cada 14 dias|cada catorce dias|cada dos semanas|cada 2 semanas|semana por medio)",
        expr,
    ):
        return FormaLeida(forma="cada_14")

    m = re.fullmatch(
        rf"(?:(?:un |los )?(?P<s1>{_RX_DIA_SEM}) por medio|"
        rf"(?:cada 14 dias|cada dos semanas|cada 2 semanas) (?:los |el )?(?P<s2>{_RX_DIA_SEM}))",
        expr,
    )
    if m:
        sem = m.group("s1") or m.group("s2")
        return FormaLeida(forma="cada_14", dia_semana=_DIAS_SEMANA[sem])

    if re.fullmatch(
        r"(?:por semana|semanal|semanalmente|todas las semanas|cada semana|"
        r"cada 7 dias|cada siete dias)",
        expr,
    ):
        return FormaLeida(forma="semana")

    m = re.fullmatch(
        rf"(?:(?:por semana|semanal|todas las semanas) )?"
        rf"(?:(?:los dias|los|todos los|cada|el) )?(?P<sem>{_RX_DIA_SEM})",
        expr,
    )
    if m:
        return FormaLeida(forma="semana", dia_semana=_DIAS_SEMANA[m.group("sem")])

    if re.fullmatch(
        r"(?:por dia(?: trabajado)?|diario|por trabajo|todos los dias|cuando termino el trabajo|por changas?|por hora|por jornal|jornal|"
        r"por obra|por viaje|por dia o por trabajo|por turno|al dia)",
        expr,
    ):
        return FormaLeida(forma="dia_o_trabajo")

    if re.fullmatch(
        r"(?:por mes|una vez por mes|1 vez por mes|todos los meses|mensual|"
        r"mensualmente|cada mes)",
        expr,
    ):
        return FormaLeida(forma="mes")

    if re.fullmatch(
        r"(?:sin fecha fija|sin dia fijo|cualquier dia|cuando me pagan|"
        r"cuando (?:pueden|puedo|quieren|pinta|me paga el cliente|me pagan los clientes)|"
        r"en cualquier momento|salteado|no tengo fecha fija|no tengo dia fijo)",
        expr,
    ):
        return FormaLeida(forma="sin_fecha")

    return None


def _quitar_monto_ignorado(expr: str) -> str:
    m = re.match(rf"^(?:{_RX_MONTO})\s+(.+)$", expr)
    return m.group(1).strip() if m else expr


def leer_forma(texto: str, suelta: bool = False) -> FormaLeida | None:
    """Lee una forma de cobro; con suelta=True acepta respuestas sin verbo."""
    if not texto or len(texto.strip()) > LARGO_MAXIMO:
        return None
    s = limpiar(texto)
    if not s:
        return None

    if re.fullmatch(
        r"(?:hago changas|vivo de changas|soy jornaler[oa]|"
        r"trabajo por (?:changas?|dia|hora|jornal|obra))",
        s,
    ):
        return FormaLeida(forma="dia_o_trabajo")

    if re.fullmatch(
        r"(?:no tengo (?:una )?(?:fecha fija|dia fijo)(?: de cobro| para cobrar)?|"
        r"no tengo (?:un )?(?:sueldo|salario|ingreso) fijo|no tengo ingresos fijos|"
        r"(?:nunca|no) se cuando cobro|no cobro siempre el mismo dia)",
        s,
    ):
        return FormaLeida(forma="sin_fecha")

    # "cambié de trabajo, ahora cobro el 10" y "en el laburo me pagan el 5": manda cómo cobra
    s = re.sub(
        r"^(?:cambie de (?:trabajo|laburo|empleo) (?:y )?(?=ahora )|"
        r"en (?:el|mi) (?:trabajo|laburo) (?=cobro |me ))",
        "",
        s,
    )

    conc_raw: str | None = None
    resto: str | None = None
    moneda: str | None = None
    m_suj = re.fullmatch(
        rf"(?:el |la |mi )?(?P<conc>{RX_CONCEPTO}) "
        r"(?:me (?:lo |la )?(?:pagan|depositan|acreditan)|(?:lo |la )?cobro|entra|cae|es)"
        r"(?: siempre| normalmente)? (?P<resto>.+)",
        s,
    )
    if m_suj:
        conc_raw = m_suj.group("conc")
        resto = m_suj.group("resto")
    else:
        m_v = re.fullmatch(
            r"(?:(?:ahora|siempre|normalmente|generalmente|por lo general) )?"
            r"(?:suelo cobrar|cobro|me pagan|me depositan|me acreditan|me cae|me entra)"
            r"(?: siempre| normalmente)? (?P<resto>.+)",
            s,
        )
        if m_v:
            resto = m_v.group("resto")

    if resto is not None:
        resto, hay_signo = re.subn(r"(?:us\$|u\$s|u\$d)\s*", "", resto)
        resto = re.sub(r"\b(?:usd|dolar|verdes)\b", "dolares", resto)
        if hay_signo or re.search(r"\bdolares\b", resto):
            moneda = "USD"
            resto = re.sub(r"\ben dolares\b", "", resto)
            resto = " ".join(re.sub(r"^dolares | dolares$", "", resto.strip()).split())
            # "el 5 1000": el monto dicho al final tampoco cambia la fecha
            resto = re.sub(r"(?<=\d) \d{3,}$", "", resto)
        # "más o menos el 5", "alrededor del 5", "tipo 5"
        resto = re.sub(
            r"^(?:mas o menos |aprox(?:imadamente)? |casi siempre |tipo )(?:el )?(?=\d)", "el ", resto
        )
        resto = re.sub(r"^(?:mas o menos |aprox(?:imadamente)? |casi siempre |tipo )", "", resto)
        resto = re.sub(r"^(?:alrededor|cerca) del ", "el ", resto)
        m_c = re.match(rf"^(?:el |la |los |mis? )(?P<conc>{RX_CONCEPTO}) (?P<mas>.+)$", resto)
        if m_c and m_c.group("conc") != "quincena":
            conc_raw = conc_raw or m_c.group("conc")
            resto = m_c.group("mas")
        forma = _parsear_expresion_forma(resto.strip())
        if forma is not None:
            forma.nombre = nombre_concepto(conc_raw)
            forma.moneda = moneda
            return forma
        sin_m = _quitar_monto_ignorado(resto)
        m_cf = re.match(
            rf"^(?P<antes>.+?) (?:(?:de |del )?(?:el |la |mi )?)(?P<conc>{RX_CONCEPTO})$",
            sin_m,
        )
        if m_cf and m_cf.group("conc") not in ("mes", "semana", "quincena", "jornal"):
            f_try = _parsear_expresion_forma(m_cf.group("antes").strip())
            if f_try is not None:
                f_try.nombre = nombre_concepto(conc_raw or m_cf.group("conc"))
                f_try.moneda = moneda
                return f_try
        if sin_m != resto:
            forma = _parsear_expresion_forma(sin_m.strip())
            if forma is not None:
                forma.nombre = nombre_concepto(conc_raw)
                forma.moneda = moneda
                return forma
        return None

    if not suelta:
        return None

    m_cs = re.match(rf"^(?:el |la |mi )(?P<conc>{RX_CONCEPTO}) (?P<mas>.+)$", s)
    if m_cs and m_cs.group("conc") != "quincena":
        forma = _parsear_expresion_forma(m_cs.group("mas").strip())
        if forma is not None:
            forma.nombre = nombre_concepto(m_cs.group("conc"))
            return forma
    return _parsear_expresion_forma(s)


def leer_dos_formas(texto: str) -> list[FormaLeida] | None:
    """Lee dos (o tres) formas en un mensaje ('uno el 5 y el otro los viernes')."""
    if not texto or len(texto.strip()) > LARGO_MAXIMO:
        return None
    s = limpiar(texto)
    if not s:
        return None

    partes = re.split(
        r"\b(?:y el otro|y otro|el otro|y el segundo|y segundo|el segundo|"
        r"y el tercero|y tercero|el tercero)\b",
        s,
    )
    if len(partes) >= 2:
        out: list[FormaLeida] = []
        for idx, seg in enumerate(partes):
            trozo = seg.strip()
            if idx == 0:
                trozo = re.sub(r"^(?:uno|el primero|primero|en uno)\b\s*", "", trozo).strip()
            else:
                trozo = re.sub(r"^(?:en )?\s*", "", trozo).strip()
            f = leer_forma(trozo, suelta=True)
            if f is None:
                return None
            out.append(f)
        return out

    if leer_forma(s, suelta=True) is not None:
        return None
    for m in re.finditer(r" y ", s):
        izq = leer_forma(s[:m.start()].strip(), suelta=True)
        der = leer_forma(s[m.end():].strip(), suelta=True)
        if izq is not None and der is not None:
            return [izq, der]
    return None
