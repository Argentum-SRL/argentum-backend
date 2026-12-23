# -*- coding: utf-8 -*-
"""
tests/test_imagen_documento.py
Pruebas unitarias para preparación de imágenes y renderizado de páginas PDF.
"""
from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

from PIL import Image

from app.routers.whatsapp.imagen_documento import (
    paginas_pdf_a_imagenes,
    preparar_imagen,
)


def test_preparar_imagen_jpeg_exif_6_rota_a_60x100():
    """Un JPEG de 100x60 con orientación EXIF 6 se transpone a 60x100."""
    img = Image.new("RGB", (100, 60), color=(20, 80, 160))
    exif = Image.Exif()
    exif[274] = 6
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    raw = buf.getvalue()

    salida, mime = preparar_imagen(raw, "image/jpeg")

    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(salida)) as img_out:
        assert img_out.format == "JPEG"
        assert img_out.size == (60, 100)


def test_preparar_imagen_png_grande_sale_jpeg_lado_mayor_2400():
    """Un PNG de 3500x100 se convierte a JPEG con lado mayor de 2400 px."""
    img = Image.new("RGB", (3500, 100), color=(40, 120, 60))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()

    salida, mime = preparar_imagen(raw, "image/png")

    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(salida)) as img_out:
        assert img_out.format == "JPEG"
        assert max(img_out.size) == 2400


def test_preparar_imagen_jpeg_chico_conserva_bytes_y_corrige_mime():
    """Un JPEG chico sin giro EXIF sale con los mismos bytes y mime image/jpeg aunque entre image/png."""
    img = Image.new("RGB", (200, 120), color=(180, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    raw = buf.getvalue()

    salida, mime = preparar_imagen(raw, "image/png")

    assert salida == raw
    assert mime == "image/jpeg"


def test_preparar_imagen_png_transparente_grande_fondo_blanco():
    """Un PNG transparente grande se aplana sobre fondo blanco y sale JPEG RGB."""
    img = Image.new("RGBA", (3500, 100), color=(0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()

    salida, mime = preparar_imagen(raw, "image/png")

    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(salida)) as img_out:
        assert img_out.format == "JPEG"
        assert img_out.mode == "RGB"
        assert max(img_out.size) == 2400
        r, g, b = img_out.getpixel((100, 10))
        assert r >= 250 and g >= 250 and b >= 250


def test_preparar_imagen_bytes_basura_salen_iguales():
    """Bytes inválidos se devuelven sin cambios junto al mime original."""
    basura = b"esto no es una imagen valida 123456"

    salida, mime = preparar_imagen(basura, "image/webp")

    assert salida == basura
    assert mime == "image/webp"


def test_preparar_imagen_supera_limite_pixeles_devuelve_original():
    """Una imagen de más de 60 millones de píxeles se devuelve igual sin decodificar."""
    fake_img = MagicMock()
    fake_img.size = (10000, 7000)
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_img
    fake_cm.__exit__.return_value = None

    raw = b"cabecera_simulada"
    with patch("app.routers.whatsapp.imagen_documento.Image.open", return_value=fake_cm):
        salida, mime = preparar_imagen(raw, "image/png")

    assert salida == raw
    assert mime == "image/png"


def test_paginas_pdf_a_imagenes_cinco_paginas_da_tres_de_2000px():
    """Un PDF de 5 páginas hecho con Pillow devuelve 3 JPEG de lado mayor 2000 (±2)."""
    paginas = [
        Image.new("RGB", (500, 400), color=(20 * i, 100, 200))
        for i in range(1, 6)
    ]
    buf = io.BytesIO()
    paginas[0].save(buf, format="PDF", save_all=True, append_images=paginas[1:])
    pdf_bytes = buf.getvalue()

    imagenes = paginas_pdf_a_imagenes(pdf_bytes)

    assert len(imagenes) == 3
    for img_bytes in imagenes:
        with Image.open(io.BytesIO(img_bytes)) as img_out:
            assert img_out.format == "JPEG"
            lado_mayor = max(img_out.size)
            assert 1998 <= lado_mayor <= 2002


def test_paginas_pdf_a_imagenes_pdf_basura_devuelve_vacio():
    """Bytes que no son PDF devuelven lista vacía."""
    assert paginas_pdf_a_imagenes(b"no es un pdf") == []
