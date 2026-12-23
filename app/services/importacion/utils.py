import re
from typing import NamedTuple


def detectar_banco(texto_pdf: str) -> str:
    """
    Detecta el banco emisor del resumen a partir del contenido de texto extraído del PDF.
    
    Esta función analiza el texto de forma insensible a mayúsculas y minúsculas y busca 
    ciertas palabras clave representativas para identificar a qué banco y tarjeta corresponde 
    el archivo.
    
    Lógica de detección:
        - Si contiene "Banco Galicia" o "bancogalicia" -> 'galicia'
        - Si contiene ("Banco de la Nación", "Banco Nacion", o "BNA") Y "VISA SIGNATURE" -> 'bna_visa'
        - Si contiene ("Banco de la Nación", "Banco Nacion", o "BNA") Y "MASTERCARD" -> 'bna_mastercard'
        - En cualquier otro caso, o si no hay coincidencia clara, devuelve -> 'generico'
        
    Parámetros:
        texto_pdf (str): El texto plano extraído de las páginas del PDF.
        
    Retorna:
        str: El identificador textual del banco ('galicia', 'bna_visa', 'bna_mastercard' o 'generico').
    """
    if not texto_pdf:
        return "generico"

    texto_lower = texto_pdf.lower()

    if "banco galicia" in texto_lower or "bancogalicia" in texto_lower:
        return "galicia"

    # Indicadores del Banco de la Nación Argentina (BNA)
    bna_indicadores = ["banco de la nación", "banco de la nacion", "banco nacion", "bna"]
    es_bna = any(indicador in texto_lower for indicador in bna_indicadores)

    if es_bna:
        if "visa signature" in texto_lower:
            return "bna_visa"
        if "mastercard" in texto_lower:
            return "bna_mastercard"

    return "generico"


def extraer_texto_pdf(pdf_bytes: bytes) -> str:
    """
    Extrae el texto inicial de un archivo PDF de manera rápida y segura.
    
    Esta función toma los datos crudos (bytes) de un archivo PDF y recupera
    el texto escrito en sus primeras 3 páginas. Se limita a las primeras
    páginas para asegurar que la lectura sea veloz y no ralentice el sistema, 
    ya que esto es suficiente para identificar a qué banco pertenece.
    
    Parámetros:
        pdf_bytes (bytes): Los bytes del archivo PDF cargado.
        
    Retorna:
        str: El texto extraído de las páginas analizadas, o un texto vacío en caso de error.
    """
    import io
    import pdfplumber

    if not pdf_bytes:
        return ""

    texto = ""
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            # Leemos como máximo las primeras 3 páginas para optimizar el rendimiento
            for i, page in enumerate(pdf.pages):
                if i >= 3:
                    break
                texto += (page.extract_text() or "") + "\n"
    except Exception:
        # En caso de error (por ejemplo, si el PDF está dañado), devolvemos texto vacío de forma segura
        pass
    return texto


# Patrones para detectar renglones de movimientos y montos en formato argentino
_RE_INICIO_FECHA = re.compile(
    r"^\s*(?:\d{1,2}[-/.]\d{1,2}(?:[-/.]\d{2,4})?|"
    r"\d{1,2}[-\s/.](?:ENE|FEB|MAR|ABR|MAY|JUN|JUL|AGO|SEP|SET|OCT|NOV|DIC|JAN|APR|AUG|DEC)"
    r"(?:[-\s/.]\d{2,4})?)\b",
    re.IGNORECASE,
)
_RE_IMPORTE_AR = re.compile(r"^-?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2}-?$")
_ETIQUETAS_PESOS = frozenset({"PESOS", "$", "ARS"})
_ETIQUETAS_DOLARES = frozenset({"DOLARES", "DÓLARES", "DOLAR", "DÓLAR", "U$S", "US$", "USD"})
# El título de la tabla de consumos trae alguna de estas, en el mismo renglón o en el de al lado
_ETIQUETAS_TABLA = frozenset({
    "FECHA", "DIA", "DÍA", "DETALLE", "DESCRIPCION", "DESCRIPCIÓN", "REFERENCIA", "CONCEPTO",
    "COMPROBANTE", "COMPROB", "CUPON", "CUPÓN", "ESTABLECIMIENTO", "COMERCIO", "MOVIMIENTO",
    "MOVIMIENTOS", "TRANSACCION", "TRANSACCIÓN", "OPERACION", "OPERACIÓN",
})
_RE_SECCION_UNA_MONEDA = re.compile(
    r"^(?:CONSUMOS|COMPRAS|MOVIMIENTOS|DETALLE|OPERACIONES)\b.*\b(?:PESOS|D[OÓ]LARES|ARS|USD)$"
)
ALTO_RENGLON_VECINO = 18.0  # puntos entre los dos renglones de un título partido
DESVIO_COLUMNA = 0.35  # cuánto se puede correr un importe de su columna (sobre la separación)


class Titulo(NamedTuple):
    """Bordes derechos de las dos columnas; firme si debajo vienen movimientos y no saldos."""

    pesos: float
    dolares: float
    firme: bool


def _filas_de_palabras(palabras) -> list[tuple[float, list[tuple[str, float]]]]:
    """Agrupa las palabras en renglones: (alto, [(texto en mayúsculas sin signos, borde derecho)])."""
    filas: list[tuple[float, list[tuple[str, float]]]] = []
    for palabra in sorted(palabras or [], key=lambda w: (float(w["top"]), float(w["x0"]))):
        top = float(palabra["top"])
        token = re.sub(r"^[^\w$]+|[^\w$]+$", "", str(palabra["text"]).strip().upper())
        if not filas or abs(top - filas[-1][0]) > 3.0:
            filas.append((top, []))
        filas[-1][1].append((token, float(palabra["x1"])))
    return filas


def _titulos_de_moneda(palabras) -> list[tuple[float, Titulo | None]]:
    """
    Los títulos de una página, de arriba hacia abajo: (alto, título).
    None corta: desde ahí ("CONSUMOS EN DOLARES", "FECHA DETALLE IMPORTE") no valen los de más arriba.
    """
    filas = _filas_de_palabras(palabras)
    etiquetas = [{t for t, _ in fila} & _ETIQUETAS_TABLA for _, fila in filas]
    titulos: list[tuple[float, Titulo | None]] = []
    for i, (top, fila) in enumerate(filas):
        if fila and _RE_INICIO_FECHA.match(fila[0][0]):
            continue  # es un movimiento
        pesos = [x1 for t, x1 in fila if t in _ETIQUETAS_PESOS]
        dolares = [x1 for t, x1 in fila if t in _ETIQUETAS_DOLARES]
        if len(pesos) == 1 and len(dolares) == 1:
            vecinos = [
                etiquetas[j] for j in (i - 1, i + 1)
                if 0 <= j < len(filas) and abs(filas[j][0] - top) <= ALTO_RENGLON_VECINO
            ]
            if etiquetas[i] or any(len(v) >= 2 for v in vecinos):
                # El primer renglón con importes de abajo: un movimiento o el saldo de un cuadro
                con_importe = next(
                    (f for _, f in filas[i + 1:] if any(_RE_IMPORTE_AR.match(t) for t, _ in f)), None
                )
                firme = bool(con_importe and _RE_INICIO_FECHA.match(con_importe[0][0]))
                titulos.append((top, Titulo(pesos[0], dolares[0], firme)))
        elif _RE_SECCION_UNA_MONEDA.match(" ".join(t for t, _ in fila)):
            titulos.append((top, None))
        elif len(etiquetas[i]) >= 2 and not pesos and not dolares:
            pegado = titulos and titulos[-1][1] and top - titulos[-1][0] <= ALTO_RENGLON_VECINO
            if not pegado:
                titulos.append((top, None))
    return titulos


def _columna_del_importe(x1: float, titulos: list[Titulo | None]) -> tuple[str | None, bool]:
    """
    "ARS" o "USD" según el título más cercano hacia arriba cuyas columnas coinciden con el
    importe, y si ese título es firme. None si ninguno coincide, o si el más cercano no es firme
    y otro de más arriba dice lo contrario. titulos va del más lejano al más cercano.
    """
    elegida: str | None = None
    for titulo in reversed(titulos):
        if titulo is None:
            break
        a_pesos, a_dolares = abs(x1 - titulo.pesos), abs(x1 - titulo.dolares)
        if min(a_pesos, a_dolares) > DESVIO_COLUMNA * abs(titulo.dolares - titulo.pesos):
            continue
        columna = "USD" if a_dolares < a_pesos else "ARS"
        if elegida is None and titulo.firme:
            return columna, True
        if elegida is not None and columna != elegida:
            return None, False
        elegida = columna
    return elegida, False


def _es_movimiento_sin_moneda(linea_texto: str) -> bool:
    """True si el renglón es un movimiento que termina en un importe y no dice de qué moneda es."""
    linea = linea_texto.strip()
    if not _RE_INICIO_FECHA.match(linea):
        return False
    tokens = linea.split()
    if len(tokens) < 2 or not _RE_IMPORTE_AR.match(tokens[-1]):
        return False
    # Un renglón que ya dice su moneda ($ o dólares) no se toca
    return "$" not in linea and "USD" not in linea.upper()


def _moneda_del_renglon(
    linea: str, x1: float, titulos: list[Titulo | None]
) -> tuple[str | None, bool]:
    """La moneda de un movimiento por su columna y si la dio un título firme."""
    columna, firme = _columna_del_importe(x1, titulos)
    anterior, ultimo = linea.split()[-2:]
    if columna is None or not _RE_IMPORTE_AR.match(anterior):
        return columna, firme
    # Importe en las dos columnas: vale la que no está en cero ("0,00 19,00")
    if anterior.strip("-") == "0,00":
        return columna, firme
    if ultimo.strip("-") == "0,00":
        return ("ARS" if columna == "USD" else "USD"), firme
    return None, False


def leer_texto_y_columnas(pdf) -> tuple[str, bool]:
    """
    Extrae el texto completo de un PDF abierto por pdfplumber y agrega " USD" al final de los
    renglones cuyo importe cae bajo la columna de dólares. El segundo valor dice si se supo la
    columna de todos: solo así vale que un renglón sin "USD" está en pesos.
    """
    paginas: list[tuple[str, list[tuple[str, str | None]]]] = []
    titulos: list[Titulo | None] = []
    cuenta = {"ARS": 0, "USD": 0, None: 0}
    todo_firme = True

    for page in pdf.pages:
        texto = page.extract_text() or ""
        renglones_pagina: list[tuple[str, str | None]] = []
        try:
            de_la_pagina = _titulos_de_moneda(page.extract_words())
            for renglon in page.extract_text_lines(return_chars=False) or []:
                linea = str(renglon["text"])
                columna = None
                if _es_movimiento_sin_moneda(linea):
                    top = float(renglon.get("top", float("inf")))
                    arriba = titulos + [c for alto, c in de_la_pagina if alto < top]
                    columna, firme = _moneda_del_renglon(linea, float(renglon["x1"]), arriba)
                    todo_firme = todo_firme and (firme or columna is None)
                    cuenta[columna] += 1
                renglones_pagina.append((linea, columna))
            titulos += [c for _, c in de_la_pagina]
        except Exception:
            renglones_pagina = []
            cuenta[None] += 1
        paginas.append((texto, renglones_pagina))

    # Casi todo en dólares no es un resumen: el título tomado era de otro cuadro
    creible = todo_firme or not (cuenta["USD"] >= 3 and cuenta["USD"] > 4 * cuenta["ARS"])
    partes: list[str] = []
    for texto, renglones_pagina in paginas:
        if creible and any(c is not None for _, c in renglones_pagina):
            texto = "\n".join(
                f"{linea.rstrip()} USD" if columna == "USD" else linea
                for linea, columna in renglones_pagina
            )
        partes.append(texto + "\n")
    conocidas = creible and cuenta[None] == 0 and cuenta["ARS"] + cuenta["USD"] > 0
    return "".join(partes), conocidas


def extraer_texto_con_moneda(pdf) -> str:
    """El texto de leer_texto_y_columnas, sin el dato de si se reconocieron las columnas."""
    return leer_texto_y_columnas(pdf)[0]


_PALABRA_NOMBRE = r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ'.]+"
_NOMBRE_TITULAR = rf"(?P<nombre>{_PALABRA_NOMBRE},?(?:\s+{_PALABRA_NOMBRE}){{1,5}})"
_RE_ABRE_TITULAR = re.compile(
    r"^\s*(?:(?:consumos|compras|movimientos)\s+(?:de|del)\s+(?:(?:titular|adicional)\s*:?\s+)?|"
    r"tarjeta\s+(?:terminada\s+en\s+|n[°ro.]*\s*)?[\dx*-]*\d{4}\s*[-–:]\s*)"
    rf"{_NOMBRE_TITULAR}\s*:?\s*$",
    re.IGNORECASE,
)
_RE_CIERRA_TITULAR = re.compile(
    r"^\s*(?:tarjeta\s+(?:\D{0,20}\s)?[\dx*-]*\d{3,}\s*-?\s+)?(?:sub)?total\s+(?:de\s+)?(?:(?:consumos|compras)(?:\s+(?:titular|adicional))?|titular|adicional)"
    rf"\s*:?\s+(?:de\s+|del\s+)?{_NOMBRE_TITULAR}(?:\s+(?:U\$S|US\$|USD|\$|\*)*\s*-?[\d.,]+-?)*(?:\s+(?:USD|\*))*\s*$",
    re.IGNORECASE,
)
# "Consumos del mes en pesos" o "Total consumos en el exterior" no nombran a nadie
_NO_ES_TITULAR = frozenset({
    "mes", "periodo", "período", "pesos", "dolares", "dólares", "cuotas", "tarjeta", "tarjetas",
    "resumen", "saldo", "visa", "mastercard", "exterior", "pais", "país", "en", "actual", "anterior",
    "credito", "crédito", "debito", "débito", "impuestos", "cargos", "pagos", "fecha", "hasta",
    "internacionales", "nacionales", "realizados", "realizadas", "con", "sin", "por", "total",
    "limite", "límite", "compra", "consumos", "cierre", "vencimiento", "cuenta", "gold", "platinum",
    "black", "signature", "classic", "internacional",
})


def _nombre_en(patron: re.Pattern, linea: str) -> str | None:
    m = patron.match(linea)
    if not m:
        return None
    nombre = " ".join(m.group("nombre").split())
    if any(p.strip(".,").lower() in _NO_ES_TITULAR for p in nombre.split()):
        return None
    return nombre


def titulares_por_renglon(texto: str) -> list[str | None]:
    """
    De quién es cada renglón de un resumen con adicionales: lo dice el título de arriba
    ("Consumos de NOMBRE") o, si no hay, el total de abajo ("TOTAL ADICIONAL NOMBRE").
    None donde el resumen no lo dice.
    """
    lineas = texto.split("\n")
    duenos: list[str | None] = [None] * len(lineas)
    abierto: str | None = None
    desde = 0  # primer renglón que todavía no tiene título ni total
    for i, linea in enumerate(lineas):
        abre = _nombre_en(_RE_ABRE_TITULAR, linea)
        if abre is not None:
            abierto = abre
            duenos[i] = abierto
            continue
        cierra = _nombre_en(_RE_CIERRA_TITULAR, linea)
        if cierra is not None:
            if abierto is None:
                duenos[desde:i + 1] = [cierra] * (i + 1 - desde)
            else:
                duenos[i] = abierto
            abierto = None
            desde = i + 1
            continue
        duenos[i] = abierto
        if abierto is not None:
            desde = i + 1
    return duenos


def anotar_titulares(lineas: list[str], duenos: list[str | None]) -> str:
    """Arma el texto de una parte con un renglón "Consumos de NOMBRE" donde cambia el titular."""
    salida: list[str] = []
    vigente: str | None = None
    for linea, dueno in zip(lineas, duenos):
        if _nombre_en(_RE_ABRE_TITULAR, linea) is not None:
            vigente = dueno
        elif dueno is not None and dueno != vigente and _RE_INICIO_FECHA.match(linea):
            salida.append(f"Consumos de {dueno}")
            vigente = dueno
        salida.append(linea)
    return "\n".join(salida)


def partir_texto(texto: str, max_caracteres: int = 2500) -> list[str]:
    """
    Parte un texto en bloques de hasta max_caracteres cortando solo entre renglones.
    Si un renglón supera el máximo, queda solo en su parte.
    """
    if not texto:
        return [""]

    lineas = texto.split("\n")
    partes: list[str] = []
    actual: list[str] = []
    largo_actual = 0

    for linea in lineas:
        largo_linea = len(linea)
        if not actual:
            actual.append(linea)
            largo_actual = largo_linea
            if largo_actual > max_caracteres:
                partes.append("\n".join(actual))
                actual = []
                largo_actual = 0
        elif largo_actual + 1 + largo_linea <= max_caracteres:
            actual.append(linea)
            largo_actual += 1 + largo_linea
        else:
            partes.append("\n".join(actual))
            if largo_linea > max_caracteres:
                partes.append(linea)
                actual = []
                largo_actual = 0
            else:
                actual = [linea]
                largo_actual = largo_linea

    if actual:
        partes.append("\n".join(actual))

    return partes


def sanitizar_texto_pdf(texto: str) -> str:
    """
    Sanitiza el texto extraído de un PDF eliminando datos personales sensibles
    como domicilio, CUIT, número de cuenta/socio y DNI, pero preserva los nombres
    de los titulares necesarios para clasificar consumos por persona.

    Esta función es de tipo best-effort (no garantiza eliminar el 100% de variantes
    posibles en todos los formatos de PDF).

    Parámetros:
        texto (str): El texto original del PDF.

    Retorna:
        str: El texto sanitizado.
    """
    if not texto:
        return ""

    lines = texto.split("\n")
    sanitized_lines = []

    # Expresiones regulares para sanitizar PII
    cuit_pattern = re.compile(r'\b\d{2}-\d{7,8}-\d\b')
    cuit_kw_pattern = re.compile(r'cuit\b.*', re.IGNORECASE)

    cuenta_patterns = [
        re.compile(r'n[°o]\s*de\s*socio\s*[\d-]+', re.IGNORECASE),
        re.compile(r'nro\.?\s*de\s*socio\s*[\d-]+', re.IGNORECASE),
        re.compile(r'c\.ahorro\s*\d+', re.IGNORECASE),
        re.compile(r'caja\s*de\s*ahorros?\s*\d+', re.IGNORECASE),
        re.compile(r'c\.cte\s*\d+', re.IGNORECASE),
        re.compile(r'n[°o]\s*de\s*cuenta\s*[\d-]+', re.IGNORECASE),
        re.compile(r'nro\.?\s*de\s*cuenta\s*[\d-]+', re.IGNORECASE),
    ]

    dni_pattern = re.compile(r'\bdni\s*(?:nro\.?|n[°o])?\s*[\d.]+', re.IGNORECASE)

    # Patrones para calle/número y código postal/localidad (en cabeceras)
    street_pattern = re.compile(r'^[A-Z\sÁÉÍÓÚÑ\.\,]+\s+\d+\s*$', re.IGNORECASE)
    postal_pattern = re.compile(r'^\d{4,5}\s+[A-Z\sÁÉÍÓÚÑ]+', re.IGNORECASE)

    skip_next_line = False

    for i, line in enumerate(lines):
        if skip_next_line:
            if not any(kw in line.lower() for kw in ("cuit", "socio", "resumen", "estado")):
                sanitized_lines.append("[DOMICILIO SANITIZADO]")
                skip_next_line = False
                continue
            skip_next_line = False

        line_strip = line.strip()

        # Si detectamos que finaliza con HOJA X/Y, salteamos la siguiente línea (que suele ser el domicilio)
        if re.search(r'HOJA\s+\d+/\d+', line_strip, re.IGNORECASE):
            skip_next_line = True

        # 1. Sanitizar CUIT
        if cuit_pattern.search(line_strip) or cuit_kw_pattern.search(line_strip):
            line_strip = "[CUIT SANITIZADO]"

        # 2. Sanitizar Cuentas/Socio
        for cp in cuenta_patterns:
            if cp.search(line_strip):
                line_strip = cp.sub("[CUENTA SANITIZADA]", line_strip)

        # 3. Sanitizar DNI
        if dni_pattern.search(line_strip):
            line_strip = dni_pattern.sub("[DNI SANITIZADO]", line_strip)

        # 4. Sanitizar domicilio en cabeceras basándonos en cercanía a 'HOJA X/Y'
        if (street_pattern.match(line_strip) or postal_pattern.match(line_strip)) and i < len(lines):
            cerca_de_hoja = False
            for offset in range(-3, 4):
                idx = i + offset
                if 0 <= idx < len(lines):
                    if re.search(r'HOJA\s+\d+/\d+', lines[idx], re.IGNORECASE):
                        cerca_de_hoja = True
                        break
            if cerca_de_hoja:
                if "MASTERCARD" in line_strip.upper() or "VISA" in line_strip.upper():
                    card_index = line_strip.upper().find("MASTERCARD")
                    if card_index == -1:
                        card_index = line_strip.upper().find("VISA")
                    line_strip = "[DOMICILIO SANITIZADO] " + line_strip[card_index:]
                else:
                    line_strip = "[DOMICILIO SANITIZADO]"

        sanitized_lines.append(line_strip)

    return "\n".join(sanitized_lines)
