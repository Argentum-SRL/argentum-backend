"""
app/routers/whatsapp/pdf_documento.py
Lectura, parsing y verificación determinística de texto en documentos PDF para WhatsApp.
Utiliza pypdf para extracción de texto y expresiones regulares para control de importes y fechas.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import io
import re
from typing import Any
import pypdf
import structlog

logger = structlog.get_logger(__name__)


def leer_texto_pdf(pdf_bytes: bytes, max_paginas: int = 6) -> tuple[str | None, str | None]:
    """
    Extrae el texto de un archivo PDF recibido en bytes.
    - Si está cifrado, prueba con clave vacía; si no abre: "PDF_CON_CLAVE".
    - Más de 6 páginas: "DEMASIADAS_PAGINAS".
    - Menos de 100 caracteres sin espacios en total: "SIN_TEXTO".
    - Cualquier otra excepción: "PDF_ILEGIBLE".
    - El texto son las páginas unidas con "\\n", recortado a 20.000 caracteres.
    Retorna (texto, None) o (None, motivo_error).
    """
    if not pdf_bytes:
        return None, "PDF_ILEGIBLE"

    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))

        if reader.is_encrypted:
            try:
                res_decrypt = reader.decrypt("")
                if res_decrypt == 0:
                    return None, "PDF_CON_CLAVE"
            except Exception:
                return None, "PDF_CON_CLAVE"

        try:
            total_paginas = len(reader.pages)
        except Exception:
            if getattr(reader, "is_encrypted", False):
                return None, "PDF_CON_CLAVE"
            return None, "PDF_ILEGIBLE"

        if total_paginas > max_paginas:
            return None, "DEMASIADAS_PAGINAS"

        textos_paginas: list[str] = []
        for p in reader.pages:
            try:
                t = p.extract_text() or ""
                textos_paginas.append(t)
            except Exception:
                if getattr(reader, "is_encrypted", False):
                    return None, "PDF_CON_CLAVE"
                return None, "PDF_ILEGIBLE"

        texto_unido = "\n".join(textos_paginas)
        chars_sin_espacios = re.sub(r"\s+", "", texto_unido)
        if len(chars_sin_espacios) < 100:
            return None, "SIN_TEXTO"

        texto_recortado = texto_unido[:20000]
        return texto_recortado, None

    except Exception:
        logger.exception("Error al leer documento PDF con pypdf")
        return None, "PDF_ILEGIBLE"


_MESES_ES: dict[str, int] = {
    "enero": 1,
    "ene": 1,
    "febrero": 2,
    "feb": 2,
    "marzo": 3,
    "mar": 3,
    "abril": 4,
    "abr": 4,
    "mayo": 5,
    "may": 5,
    "junio": 6,
    "jun": 6,
    "julio": 7,
    "jul": 7,
    "agosto": 8,
    "ago": 8,
    "septiembre": 9,
    "setiembre": 9,
    "sep": 9,
    "set": 9,
    "octubre": 10,
    "oct": 10,
    "noviembre": 11,
    "nov": 11,
    "diciembre": 12,
    "dic": 12,
}


def montos_en_texto(texto: str) -> set[Decimal]:
    """
    Extrae del texto importes en formato argentino (con coma decimal) y enteros con
    signo de moneda ($, ARS, USD, U$S, US$; sin decimales pegados).
    Retorna un set con los montos como Decimal.
    """
    if not texto:
        return set()

    montos: set[Decimal] = set()

    # 1. Formato argentino: 15.000,50 o 15000,50
    patron_ar = re.compile(r'(?<![\d.])(?:(\d{1,3}(?:\.\d{3})+)|(\d+)),(\d{2})(?!\d)')
    for m in patron_ar.finditer(texto):
        miles_part = m.group(1)
        entero_simple = m.group(2)
        dec_part = m.group(3)
        entero = miles_part.replace(".", "") if miles_part is not None else (entero_simple or "0")
        try:
            montos.add(Decimal(f"{entero}.{dec_part}"))
        except (InvalidOperation, ValueError):
            pass

    # 2. Enteros con signo de moneda adelante: $ 15.000, $ 15,000, $ 15000 (sin decimales después)
    patron_entero = re.compile(
        r'(?:(?<![A-Za-z])(?:US\$|U\$S|ARS|USD)|\$)[ \t]*'
        r'(?:(\d{1,3}(?:\.\d{3})+)|(\d{1,3}(?:,\d{3})+)|(\d+))(?!\d|[.,]\d)',
        re.IGNORECASE,
    )
    for m in patron_entero.finditer(texto):
        miles_punto = m.group(1)
        miles_coma = m.group(2)
        entero_simple = m.group(3)
        if miles_punto is not None:
            entero = miles_punto.replace(".", "")
        elif miles_coma is not None:
            entero = miles_coma.replace(",", "")
        else:
            entero = entero_simple or "0"
        try:
            montos.add(Decimal(entero))
        except (InvalidOperation, ValueError):
            pass

    return montos


def montos_con_punto_en_texto(texto: str) -> set[Decimal]:
    """Importes con punto decimal (1,234.56 y 1234.56): solo para verificar lo que leyó la IA."""
    montos: set[Decimal] = set()
    patron_punto = re.compile(r'(?<![\d.,])(?:(\d{1,3}(?:,\d{3})+)|(\d+))\.(\d{2})(?![\d.,])')
    for m in patron_punto.finditer(texto):
        miles_part = m.group(1)
        entero_simple = m.group(2)
        dec_part = m.group(3)
        entero = miles_part.replace(",", "") if miles_part is not None else (entero_simple or "0")
        try:
            montos.add(Decimal(f"{entero}.{dec_part}"))
        except (InvalidOperation, ValueError):
            pass

    return montos


def fechas_en_texto(texto: str) -> set[date]:
    """
    Extrae del texto fechas válidas en formatos dd/mm/aaaa, dd/mm/aa (20aa),
    aaaa-mm-dd y fechas con mes en español (entero o de tres letras).
    Retorna un set con las fechas como date.
    """
    if not texto:
        return set()

    fechas: set[date] = set()

    # 1. dd/mm/aaaa (con /, . o -)
    patron_dmy4 = re.compile(r'(?<!\d)(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})(?!\d)')
    for m in patron_dmy4.finditer(texto):
        try:
            fechas.add(date(int(m.group(3)), int(m.group(2)), int(m.group(1))))
        except (ValueError, TypeError):
            pass

    # 2. dd/mm/aa -> 20aa (con /, . o -)
    patron_dmy2 = re.compile(r'(?<!\d)(\d{1,2})[/.-](\d{1,2})[/.-](\d{2})(?!\d)')
    for m in patron_dmy2.finditer(texto):
        try:
            fechas.add(date(2000 + int(m.group(3)), int(m.group(2)), int(m.group(1))))
        except (ValueError, TypeError):
            pass

    # 3. aaaa-mm-dd
    patron_iso = re.compile(r'(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)')
    for m in patron_iso.finditer(texto):
        try:
            fechas.add(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except (ValueError, TypeError):
            pass

    # 4. Mes en español: "12 de enero de 2026", "12 ene 2026", "12-ene-26"
    meses_alt = "|".join(sorted(_MESES_ES.keys(), key=len, reverse=True))
    patron_es = re.compile(
        rf'(?<!\d)(\d{{1,2}})(?:\s+de\s+|\s*[-/]\s*|\s+)({meses_alt})\.?'
        r'(?:\s+(?:de|del)\s+|\s*[-/]\s*|\s+)(\d{4}|\d{2})(?!\d)',
        re.IGNORECASE,
    )
    for m in patron_es.finditer(texto):
        try:
            dia = int(m.group(1))
            mes = _MESES_ES[m.group(2).lower()]
            anio_raw = m.group(3)
            anio = 2000 + int(anio_raw) if len(anio_raw) == 2 else int(anio_raw)
            fechas.add(date(anio, mes, dia))
        except (ValueError, TypeError, KeyError):
            pass

    return fechas


def _monto_en_texto_o_resta(
    monto: Decimal | None,
    montos_texto: set[Decimal],
    total_doc: Decimal | None,
    saldo_ant: Decimal | None,
) -> bool:
    """Verifica si el monto figura en el texto o coincide con total_documento - saldo_anterior."""
    if monto is None:
        return False
    if any(monto == m_txt for m_txt in montos_texto):
        return True
    if (
        total_doc is not None
        and saldo_ant is not None
        and any(total_doc == m_txt for m_txt in montos_texto)
        and any(saldo_ant == m_txt for m_txt in montos_texto)
        and (total_doc - saldo_ant) == monto
    ):
        return True
    return False


def verificar_extraccion_contra_texto(resultado: Any, texto: str) -> bool:
    """
    Verifica que la extracción corresponda fidedignamente al texto del PDF.
    Es verdadero solo si:
    - hay movimientos, rendimientos u omitidos;
    - todos los montos de movimientos, rendimientos y cuotas están en montos_en_texto
      (o coinciden con total_documento - saldo_anterior cuando ambos están en el texto);
    - el vencimiento y las fechas de las cuotas (si hay) están en fechas_en_texto.
    """
    if not resultado:
        return False

    montos = montos_en_texto(texto) | montos_con_punto_en_texto(texto)
    fechas = fechas_en_texto(texto)

    movimientos = getattr(resultado, "movimientos", None) or []
    rendimientos = getattr(resultado, "rendimientos", None) or []
    omitidos = getattr(resultado, "omitidos", None) or []
    if not movimientos and not rendimientos and not omitidos:
        return False

    total_doc = getattr(resultado, "total_documento", None)
    saldo_ant = getattr(resultado, "saldo_anterior", None)

    for mov in movimientos:
        monto = getattr(mov, "monto", None)
        if not _monto_en_texto_o_resta(monto, montos, total_doc, saldo_ant):
            return False

    for rend in rendimientos:
        r_monto = rend.get("monto") if isinstance(rend, dict) else getattr(rend, "monto", None)
        if r_monto is not None and not isinstance(r_monto, Decimal):
            try:
                r_monto = Decimal(str(r_monto))
            except (InvalidOperation, ValueError):
                return False
        if not _monto_en_texto_o_resta(r_monto, montos, None, None):
            return False

    vencimiento = getattr(resultado, "vencimiento", None)
    if vencimiento is not None:
        if isinstance(vencimiento, str):
            try:
                vencimiento = date.fromisoformat(vencimiento)
            except ValueError:
                return False
        if vencimiento not in fechas:
            return False

    cuotas = getattr(resultado, "cuotas", None) or []
    for c in cuotas:
        if isinstance(c, tuple) and len(c) == 2:
            c_venc, c_monto = c
        elif isinstance(c, dict):
            c_venc = c.get("vencimiento")
            c_monto = c.get("monto")
        else:
            c_venc = getattr(c, "vencimiento", None)
            c_monto = getattr(c, "monto", None)

        if isinstance(c_venc, str):
            try:
                c_venc = date.fromisoformat(c_venc)
            except ValueError:
                return False

        if c_venc is None or c_venc not in fechas:
            return False

        if c_monto is None:
            return False
        if not isinstance(c_monto, Decimal):
            try:
                c_monto = Decimal(str(c_monto))
            except (InvalidOperation, ValueError):
                return False

        if not _monto_en_texto_o_resta(c_monto, montos, total_doc, saldo_ant):
            return False

    return True


def fecha_solo_fiscal(fecha: date | str | None, texto: str) -> bool:
    """
    Devuelve True si cada aparición de la fecha (dd/mm/aaaa) en el texto tiene,
    en los 60 caracteres anteriores, una coincidencia de C.E.S.P. o C.A.E., sin importar mayúsculas.
    Si la fecha no aparece en el texto: False.
    """
    if not fecha or not texto:
        return False

    if isinstance(fecha, date):
        d_str = f"{fecha.day:02d}/{fecha.month:02d}/{fecha.year:04d}"
    elif isinstance(fecha, str):
        s = fecha.strip()
        m_iso = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
        m_arg = re.match(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})$", s)
        if m_iso:
            d_str = f"{int(m_iso.group(3)):02d}/{int(m_iso.group(2)):02d}/{int(m_iso.group(1)):04d}"
        elif m_arg:
            d_str = f"{int(m_arg.group(1)):02d}/{int(m_arg.group(2)):02d}/{int(m_arg.group(3)):04d}"
        else:
            d_str = s
    else:
        return False

    patron_fecha = re.compile(rf"(?<!\d){re.escape(d_str)}(?!\d)")
    matches = list(patron_fecha.finditer(texto))
    if not matches:
        return False

    patron_fiscal = re.compile(r"\bC\.?\s*E\.?\s*S\.?\s*P\b|\bC\.?\s*A\.?\s*E\b", re.IGNORECASE)

    for m in matches:
        start_idx = m.start()
        ventana = texto[max(0, start_idx - 60) : start_idx]
        if not patron_fiscal.search(ventana):
            return False

    return True


def vencimiento_por_texto(texto: str) -> date | None:
    """
    Busca las fechas dd/mm/aaaa cuyo texto anterior (hasta 30 caracteres, sin los
    espacios ni saltos del final) termina, sin importar mayúsculas ni tildes, en
    "pagar hasta", "pagar hasta el", "vence el", "vence el dia", "vencimiento",
    "vencimiento:" o "fecha de vencimiento:".
    Descarta las que fecha_solo_fiscal marca.
    Si queda exactamente una fecha distinta, la devuelve; si no, devuelve None.
    """
    if not texto:
        return None

    import unicodedata

    terminaciones = (
        "pagar hasta",
        "pagar hasta el",
        "vence el",
        "vence el dia",
        "vencimiento",
        "vencimiento:",
        "fecha de vencimiento:",
    )

    patron_fecha = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)")
    fechas_candidatas: set[date] = set()

    for m in patron_fecha.finditer(texto):
        try:
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except (ValueError, TypeError):
            continue

        start_idx = m.start()
        ant = texto[max(0, start_idx - 30) : start_idx].rstrip(" \t\r\n")
        ant_nfd = unicodedata.normalize("NFD", ant)
        ant_sin_tildes = "".join(c for c in ant_nfd if unicodedata.category(c) != "Mn").lower()

        if any(ant_sin_tildes.endswith(term) for term in terminaciones):
            if not fecha_solo_fiscal(d, texto):
                fechas_candidatas.add(d)

    if len(fechas_candidatas) == 1:
        return next(iter(fechas_candidatas))

    return None

