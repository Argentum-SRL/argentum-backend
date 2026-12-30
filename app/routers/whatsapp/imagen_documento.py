"""
app/routers/whatsapp/imagen_documento.py
Preparación de imágenes y renderizado de páginas PDF para extracción visual en WhatsApp.
Sin acceso a base de datos ni a red.
"""
from __future__ import annotations

import io
import threading

from PIL import Image, ImageOps
import pypdfium2 as pdfium
import structlog

logger = structlog.get_logger(__name__)

MAX_PIXELES_IMAGEN = 60_000_000
MAX_BYTES_DIRECTO = 4 * 1024 * 1024
MAX_LADO_DIRECTO = 3000
MAX_LADO_FINAL = 2400
CALIDAD_JPEG_IMAGEN = 90
LADO_MAYOR_PDF_PX = 2000.0
ESCALA_MAXIMA_PDF = 6.0
CALIDAD_JPEG_PDF = 85

_MIMES_DIRECTOS: dict[str, str] = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}

_PDFIUM_LOCK = threading.Lock()


def preparar_imagen(datos: bytes, mime: str) -> tuple[bytes, str]:
    """
    Normaliza una imagen recibida antes de enviarla al modelo de visión:
    - Si no se puede abrir o supera 60 millones de píxeles, devuelve (datos, mime) sin decodificar.
    - Si ya es JPEG/PNG/WEBP sin giro EXIF, pesa <= 4 MB y su lado mayor es <= 3000 px,
      devuelve los mismos bytes con el mime real del formato.
    - En otro caso, corrige orientación EXIF, aplana transparencia sobre fondo blanco,
      convierte a RGB, achica a 2400 px de lado mayor si excede y guarda como JPEG calidad 90.
    """
    if not datos:
        return datos, mime

    try:
        with Image.open(io.BytesIO(datos)) as img:
            ancho, alto = img.size
            if ancho * alto > MAX_PIXELES_IMAGEN:
                return datos, mime

            fmt = (img.format or "").upper()
            exif = img.getexif()
            orientacion = exif.get(274) if exif else None
            tiene_giro_exif = orientacion is not None and orientacion != 1

            if (
                fmt in _MIMES_DIRECTOS
                and not tiene_giro_exif
                and len(datos) <= MAX_BYTES_DIRECTO
                and max(ancho, alto) <= MAX_LADO_DIRECTO
            ):
                return datos, _MIMES_DIRECTOS[fmt]

            img_proc = ImageOps.exif_transpose(img)
            tiene_transparencia = (
                img_proc.mode in ("RGBA", "LA", "PA", "RGBa")
                or "transparency" in img_proc.info
            )
            if tiene_transparencia:
                rgba = img_proc.convert("RGBA")
                fondo = Image.new("RGB", rgba.size, (255, 255, 255))
                fondo.paste(rgba, mask=rgba.getchannel("A"))
                img_proc = fondo
            elif img_proc.mode != "RGB":
                img_proc = img_proc.convert("RGB")

            if max(img_proc.size) > MAX_LADO_FINAL:
                img_proc.thumbnail(
                    (MAX_LADO_FINAL, MAX_LADO_FINAL),
                    Image.Resampling.LANCZOS,
                )

            salida = io.BytesIO()
            img_proc.save(salida, format="JPEG", quality=CALIDAD_JPEG_IMAGEN)
            return salida.getvalue(), "image/jpeg"
    except Exception:
        logger.exception("whatsapp_preparar_imagen_error")
        return datos, mime


def dar_vuelta(datos: bytes) -> bytes | None:
    """Gira 180 grados una imagen ya preparada y la devuelve en JPEG; None si no se puede abrir."""
    try:
        with Image.open(io.BytesIO(datos)) as img:
            salida = io.BytesIO()
            img.convert("RGB").transpose(Image.Transpose.ROTATE_180).save(
                salida, format="JPEG", quality=CALIDAD_JPEG_IMAGEN
            )
            return salida.getvalue()
    except Exception:
        logger.exception("whatsapp_dar_vuelta_error")
        return None


def paginas_pdf_a_imagenes(pdf_bytes: bytes, max_paginas: int = 3) -> list[bytes]:
    """
    Convierte las primeras max_paginas páginas de un PDF a imágenes JPEG (calidad 85)
    con lado mayor en 2000 px (tope de escala 6).
    Serializa todo el uso de pypdfium2 con un Lock de módulo y cierra páginas y documento.
    """
    if not pdf_bytes or max_paginas <= 0:
        return []

    with _PDFIUM_LOCK:
        doc = None
        try:
            doc = pdfium.PdfDocument(pdf_bytes)
            total = min(len(doc), max_paginas)
            imagenes: list[bytes] = []

            for idx in range(total):
                pagina = None
                bitmap = None
                try:
                    pagina = doc[idx]
                    ancho_pt, alto_pt = pagina.get_size()
                    lado_mayor = max(ancho_pt, alto_pt)
                    if lado_mayor <= 0:
                        continue
                    escala = min(LADO_MAYOR_PDF_PX / lado_mayor, ESCALA_MAXIMA_PDF)
                    bitmap = pagina.render(scale=escala)
                    pil_img = bitmap.to_pil()
                    if pil_img.mode != "RGB":
                        pil_img = pil_img.convert("RGB")
                    salida = io.BytesIO()
                    pil_img.save(salida, format="JPEG", quality=CALIDAD_JPEG_PDF)
                    imagenes.append(salida.getvalue())
                finally:
                    if bitmap is not None:
                        bitmap.close()
                    if pagina is not None:
                        pagina.close()

            return imagenes
        except Exception:
            logger.exception("whatsapp_paginas_pdf_a_imagenes_error")
            return []
        finally:
            if doc is not None:
                doc.close()
