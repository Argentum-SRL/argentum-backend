import re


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
_ETIQUETAS_PESOS = frozenset({"PESOS", "$"})
_ETIQUETAS_DOLARES = frozenset({"DOLARES", "DÓLARES", "U$S", "US$", "USD"})
# El título de la tabla de consumos trae alguna de estas; un cuadro de totales, no
_ETIQUETAS_TABLA = frozenset({
    "FECHA", "DETALLE", "DESCRIPCION", "DESCRIPCIÓN", "REFERENCIA", "CONCEPTO", "COMPROBANTE",
})


def _buscar_encabezado_moneda(palabras) -> tuple[float, float] | None:
    """Busca el título de la tabla de consumos con columnas de pesos y dólares; devuelve sus x1."""
    if not palabras:
        return None
    lista_palabras = list(palabras)
    if not lista_palabras:
        return None

    ordenadas = sorted(lista_palabras, key=lambda w: (float(w["top"]), float(w["x0"])))
    filas: list[list[dict]] = []
    for palabra in ordenadas:
        top = float(palabra["top"])
        if not filas or abs(top - float(filas[-1][0]["top"])) > 3.0:
            filas.append([palabra])
        else:
            filas[-1].append(palabra)

    for fila in filas:
        x1_pesos: float | None = None
        x1_dolares: float | None = None
        es_tabla = False
        for palabra in fila:
            token = re.sub(r"^[^\w$]+|[^\w$]+$", "", str(palabra["text"]).strip().upper())
            es_tabla = es_tabla or token in _ETIQUETAS_TABLA
            if token in _ETIQUETAS_PESOS:
                x1_pesos = float(palabra["x1"])
            elif token in _ETIQUETAS_DOLARES:
                x1_dolares = float(palabra["x1"])
        if es_tabla and x1_pesos is not None and x1_dolares is not None:
            return x1_pesos, x1_dolares

    return None


def _debe_marcar_usd(
    linea_texto: str,
    linea_x1: float,
    x1_pesos: float,
    x1_dolares: float,
) -> bool:
    """Determina si un renglón corresponde a un importe en la columna de dólares."""
    linea_limpia = linea_texto.strip()
    if not linea_limpia or not _RE_INICIO_FECHA.match(linea_limpia):
        return False

    tokens = linea_limpia.split()
    if len(tokens) < 2 or not _RE_IMPORTE_AR.match(tokens[-1]):
        return False

    # Si la palabra anterior también es un importe, el renglón trae ambas columnas
    if _RE_IMPORTE_AR.match(tokens[-2]):
        return False

    linea_upper = linea_limpia.upper()
    # Un renglón que ya dice su moneda ($ o dólares) no se toca
    if "$" in linea_upper or "USD" in linea_upper:
        return False

    return abs(linea_x1 - x1_dolares) < abs(linea_x1 - x1_pesos)


def extraer_texto_con_moneda(pdf) -> str:
    """
    Extrae el texto completo de un PDF abierto por pdfplumber y agrega " USD" al final
    de los renglones cuyo importe cae bajo la columna de dólares.
    """
    partes_paginas: list[str] = []
    x1_pesos: float | None = None
    x1_dolares: float | None = None

    for page in pdf.pages:
        texto = page.extract_text() or ""
        texto_pagina = texto
        try:
            encabezado = _buscar_encabezado_moneda(page.extract_words())
            if encabezado is not None:
                x1_pesos, x1_dolares = encabezado

            if x1_pesos is not None and x1_dolares is not None:
                renglones = page.extract_text_lines(return_chars=False)
                if renglones:
                    lineas_salida: list[str] = []
                    for renglon in renglones:
                        linea_txt = str(renglon["text"])
                        linea_x1 = float(renglon["x1"])
                        if _debe_marcar_usd(linea_txt, linea_x1, x1_pesos, x1_dolares):
                            linea_txt = f"{linea_txt.rstrip()} USD"
                        lineas_salida.append(linea_txt)
                    if lineas_salida:
                        texto_pagina = "\n".join(lineas_salida)
        except Exception:
            texto_pagina = texto

        partes_paginas.append(texto_pagina + "\n")

    return "".join(partes_paginas)


_PALABRA_NOMBRE = r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ'.]+"
_NOMBRE_TITULAR = rf"(?P<nombre>{_PALABRA_NOMBRE},?(?:\s+{_PALABRA_NOMBRE}){{1,5}})"
_RE_ABRE_TITULAR = re.compile(
    rf"^\s*(?:consumos|compras|movimientos)\s+(?:de|del)\s+(?:(?:titular|adicional)\s*:?\s+)?{_NOMBRE_TITULAR}\s*:?\s*$",
    re.IGNORECASE,
)
_RE_CIERRA_TITULAR = re.compile(
    r"^\s*(?:sub)?total\s+(?:de\s+)?(?:(?:consumos|compras)(?:\s+(?:titular|adicional))?|titular|adicional)"
    rf"\s*:?\s+(?:de\s+|del\s+)?{_NOMBRE_TITULAR}(?:\s+(?:U\$S|US\$|USD|\$)?\s*-?[\d.,]+-?)*(?:\s+USD)?\s*$",
    re.IGNORECASE,
)
# "Consumos del mes en pesos" o "Total consumos en el exterior" no nombran a nadie
_NO_ES_TITULAR = frozenset({
    "mes", "periodo", "período", "pesos", "dolares", "dólares", "cuotas", "tarjeta", "tarjetas",
    "resumen", "saldo", "visa", "mastercard", "exterior", "pais", "país", "en", "actual", "anterior",
    "credito", "crédito", "debito", "débito", "impuestos", "cargos", "pagos", "fecha", "hasta",
    "internacionales", "nacionales", "realizados", "realizadas", "con", "sin", "por", "total",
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
