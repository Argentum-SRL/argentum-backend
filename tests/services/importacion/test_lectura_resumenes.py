"""
Tests unitarios para la mejora de lectura de resúmenes de tarjeta:
moneda por columna, partición por renglones, lectura en partes con IA y parser Galicia.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import json
import threading
from unittest.mock import MagicMock, patch

import pdfplumber

from app.core.config import settings
from app.services.importacion.lectura_ia import NOTA_MONEDA, leer_transacciones_por_partes
from app.services.importacion.parser_bna_mastercard import parsear_bna_mastercard
from app.services.importacion.parser_galicia import parsear_galicia
from app.services.importacion.parser_generico import parsear_generico
from app.services.importacion.utils import extraer_texto_con_moneda, partir_texto

try:
    from reportlab.pdfgen import canvas as rl_canvas
    TIENE_REPORTLAB = True
except ImportError:
    TIENE_REPORTLAB = False


def _crear_respuesta_openai(
    contenido: str | None,
    finish_reason: str = "stop",
) -> MagicMock:
    """Construye una respuesta simulada de OpenAI chat.completions.create."""
    choice = MagicMock()
    choice.finish_reason = finish_reason
    choice.message.content = contenido
    resp = MagicMock()
    resp.choices = [choice]
    return resp


def _crear_pdf_con_columnas_reportlab() -> bytes:
    """Genera un PDF real en memoria con columnas PESOS y DOLARES usando reportlab."""
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf)
    c.setFont("Helvetica", 10)
    # Encabezado con columnas PESOS y DOLARES
    c.drawString(40, 760, "FECHA")
    c.drawString(110, 760, "DESCRIPCION")
    c.drawRightString(410, 760, "PESOS")
    c.drawRightString(530, 760, "DOLARES")

    # Movimiento en pesos (bajo x1=410)
    c.drawString(40, 735, "15-05-26 SUPERMERCADO COTO")
    c.drawRightString(410, 735, "15.000,00")

    # Movimiento en dólares (bajo x1=530)
    c.drawString(40, 715, "16-05-26 NETFLIX")
    c.drawRightString(530, 715, "12,99")

    # Movimiento con ambas columnas (no debe marcarse como USD)
    c.drawString(40, 695, "17-05-26 FARMACIA CENTRAL")
    c.drawRightString(410, 695, "2.500,00")
    c.drawRightString(530, 695, "0,00")

    c.showPage()
    # Segunda página sin encabezado: debe heredar las columnas de la página 1
    c.setFont("Helvetica", 10)
    c.drawString(40, 740, "18-05-26 SPOTIFY")
    c.drawRightString(530, 740, "8,99")
    c.save()
    return buf.getvalue()


def _crear_pdf_sin_encabezado_reportlab() -> bytes:
    """Genera un PDF real en memoria sin encabezado PESOS/DOLARES."""
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf)
    c.setFont("Helvetica", 10)
    c.drawString(40, 750, "RESUMEN SIMPLE SIN COLUMNAS")
    c.drawString(40, 730, "15-05-26 KIOSCO CENTRAL 1.250,00")
    c.save()
    return buf.getvalue()


def test_galicia_usd_carrefour_y_cuotas():
    """Verifica YouTube en USD, CARREFOUR 24/7 sin cuotas y MERPAGO cuota 5 de 6."""
    texto_galicia = (
        "BANCO GALICIA\n"
        "DETALLE DE CARGOS EN PESOS\n"
        "DESDE EL 01-03-26 HASTA EL 31-03-26\n"
        "TARJETA 4321 Total Consumos de JUAN PEREZ\n"
        "17-07-26 GOOGLE *YouTube P1mPPERx USD 3,19 990865 3,19\n"
        "15-11-26 K CARREFOUR 24/7 123456 74.110,00\n"
        "05-03-26 * MERPAGO*UNIVERSOBAZA 05/06 664985 5.195,33\n"
    )

    mock_page = MagicMock()
    mock_page.extract_text.return_value = texto_galicia
    mock_pdf = MagicMock()
    mock_pdf.__enter__.return_value = mock_pdf
    mock_pdf.pages = [mock_page]

    with patch("pdfplumber.open", return_value=mock_pdf):
        res = parsear_galicia(b"dummy pdf bytes")

    assert res.banco == "galicia"
    assert res.confianza == 0.95
    assert len(res.transacciones) == 3

    yt = res.transacciones[0]
    assert yt.fecha == date(2026, 7, 17)
    assert yt.descripcion == "GOOGLE *YouTube P1mPPERx"
    assert yt.monto == Decimal("3.19")
    assert yt.moneda == "USD"
    assert yt.cuota_actual is None
    assert yt.cuota_total is None

    carrefour = res.transacciones[1]
    assert carrefour.fecha == date(2026, 11, 15)
    assert carrefour.descripcion == "CARREFOUR 24/7"
    assert carrefour.monto == Decimal("74110.00")
    assert carrefour.moneda == "ARS"
    assert carrefour.cuota_actual is None
    assert carrefour.cuota_total is None

    merpago = res.transacciones[2]
    assert merpago.fecha == date(2026, 3, 5)
    assert merpago.descripcion == "MERPAGO*UNIVERSOBAZA"
    assert merpago.monto == Decimal("5195.33")
    assert merpago.moneda == "ARS"
    assert merpago.cuota_actual == 5
    assert merpago.cuota_total == 6


def test_extraer_texto_con_moneda_con_y_sin_encabezado():
    """Verifica el marcado de dólares por columna y el fallback a extract_text sin encabezado."""
    if TIENE_REPORTLAB:
        pdf_con_cols = _crear_pdf_con_columnas_reportlab()
        with pdfplumber.open(io.BytesIO(pdf_con_cols)) as pdf:
            texto = extraer_texto_con_moneda(pdf)

        lineas = [ln.strip() for ln in texto.splitlines() if ln.strip()]
        linea_coto = next(ln for ln in lineas if "SUPERMERCADO COTO" in ln)
        linea_netflix = next(ln for ln in lineas if "NETFLIX" in ln)
        linea_farmacia = next(ln for ln in lineas if "FARMACIA CENTRAL" in ln)
        linea_spotify = next(ln for ln in lineas if "SPOTIFY" in ln)

        assert not linea_coto.endswith(" USD")
        assert linea_netflix.endswith("12,99 USD")
        assert not linea_farmacia.endswith(" USD")
        assert linea_spotify.endswith("8,99 USD")

        pdf_sin_enc = _crear_pdf_sin_encabezado_reportlab()
        with pdfplumber.open(io.BytesIO(pdf_sin_enc)) as pdf:
            esperado = (pdf.pages[0].extract_text() or "") + "\n"
            obtenido = extraer_texto_con_moneda(pdf)
        assert obtenido == esperado
    else:
        # Simulación equivalente si reportlab no está instalado
        page_con_enc = MagicMock()
        page_con_enc.extract_text.return_value = "fallback"
        page_con_enc.extract_words.return_value = [
            {"text": "FECHA", "x0": 40, "x1": 80, "top": 100},
            {"text": "PESOS", "x0": 370, "x1": 410, "top": 100},
            {"text": "DOLARES", "x0": 480, "x1": 530, "top": 100},
        ]
        page_con_enc.extract_text_lines.return_value = [
            {"text": "FECHA PESOS DOLARES", "x1": 530},
            {"text": "15-05-26 SUPERMERCADO COTO 15.000,00", "x1": 410},
            {"text": "16-05-26 NETFLIX 12,99", "x1": 530},
            {"text": "17-05-26 FARMACIA CENTRAL 2.500,00 0,00", "x1": 530},
        ]
        pdf_mock = MagicMock()
        pdf_mock.pages = [page_con_enc]

        texto = extraer_texto_con_moneda(pdf_mock)
        assert "15-05-26 SUPERMERCADO COTO 15.000,00\n" in texto
        assert "16-05-26 NETFLIX 12,99 USD\n" in texto
        assert "17-05-26 FARMACIA CENTRAL 2.500,00 0,00\n" in texto

        page_sin_enc = MagicMock()
        page_sin_enc.extract_text.return_value = "SIN ENCABEZADO\n15-05-26 KIOSCO 1.000,00"
        page_sin_enc.extract_words.return_value = [
            {"text": "SIN", "x0": 10, "x1": 30, "top": 100},
            {"text": "ENCABEZADO", "x0": 35, "x1": 90, "top": 100},
        ]
        pdf_sin_mock = MagicMock()
        pdf_sin_mock.pages = [page_sin_enc]
        assert extraer_texto_con_moneda(pdf_sin_mock) == "SIN ENCABEZADO\n15-05-26 KIOSCO 1.000,00\n"


def test_partir_texto_sin_perdida_y_respetando_tope():
    """Verifica que partir_texto reconstruya exacto el texto y cada parte respete el tope."""
    renglones = [
        f"{i:02d}-05-26 COMERCIO NUMERO {i:03d} DESCRIPCION LARGA DE CONSUMO {i * 100},00"
        for i in range(1, 160)
    ]
    texto = "\n".join(renglones)

    partes = partir_texto(texto, max_caracteres=2500)

    assert len(partes) > 1
    assert "\n".join(partes) == texto
    assert all(len(p) <= 2500 for p in partes)

    # Un renglón más largo que el tope queda solo en su parte
    renglon_gigante = "A" * 3000
    texto_con_gigante = f"linea corta 1\n{renglon_gigante}\nlinea corta 2"
    partes_gigante = partir_texto(texto_con_gigante, max_caracteres=2500)
    assert partes_gigante == ["linea corta 1", renglon_gigante, "linea corta 2"]
    assert "\n".join(partes_gigante) == texto_con_gigante


def test_leer_transacciones_por_partes_tres_partes_en_orden():
    """Con 3 partes, devuelve las transacciones completas y en orden, registrando uso en el hilo principal."""
    lineas_p1 = [f"01-05-26 COMERCIO_A_{i:02d} " + ("X" * 55) + " 1.000,00" for i in range(25)]
    lineas_p2 = [f"02-05-26 COMERCIO_B_{i:02d} " + ("Y" * 55) + " 2.000,00" for i in range(25)]
    lineas_p3 = [f"03-05-26 COMERCIO_C_{i:02d} " + ("Z" * 55) + " 3.000,00" for i in range(25)]
    texto = "\n".join(lineas_p1 + lineas_p2 + lineas_p3)
    partes_esperadas = partir_texto(texto, max_caracteres=2500)
    assert len(partes_esperadas) == 3

    hilo_principal = threading.get_ident()
    hilos_registro: list[int] = []
    mensajes_recibidos: list[str] = []

    def _simular_create(**kwargs):
        user_msg = kwargs["messages"][1]["content"]
        mensajes_recibidos.append(user_msg)
        if "Es la parte 1 de 3" in user_msg:
            payload = {
                "titular_detectado": "MARIA GOMEZ",
                "ultimos_4_digitos": "",
                "transacciones": [
                    {"fecha": "2026-05-01", "descripcion": "TX_PARTE_1", "monto": 100.0, "moneda": "ARS"}
                ],
            }
        elif "Es la parte 2 de 3" in user_msg:
            payload = {
                "titular_detectado": "OTRO NOMBRE",
                "ultimos_4_digitos": "9876",
                "transacciones": [
                    {"fecha": "2026-05-02", "descripcion": "TX_PARTE_2", "monto": 200.0, "moneda": "ARS"}
                ],
            }
        else:
            payload = {
                "titular_detectado": None,
                "ultimos_4_digitos": "1111",
                "transacciones": [
                    {"fecha": "2026-05-03", "descripcion": "TX_PARTE_3", "monto": 300.0, "moneda": "USD"}
                ],
            }
        return _crear_respuesta_openai(json.dumps(payload))

    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = _simular_create

    def _registrar_mock(**kwargs):
        hilos_registro.append(threading.get_ident())

    with (
        patch("app.services.uso_ia_service.registrar_uso_ia", side_effect=_registrar_mock),
        patch.object(settings, "OPENAI_MODEL", "gpt-4o-mini-2024-07-18"),
    ):
        resultado = leer_transacciones_por_partes(texto, "SYS", "test_3_partes", mock_client)

    assert resultado is not None
    assert resultado["titular_detectado"] == "MARIA GOMEZ"
    assert resultado["ultimos_4_digitos"] == "9876"
    assert [t["descripcion"] for t in resultado["transacciones"]] == [
        "TX_PARTE_1",
        "TX_PARTE_2",
        "TX_PARTE_3",
    ]
    assert len(hilos_registro) == 3
    assert all(h == hilo_principal for h in hilos_registro)
    assert all(NOTA_MONEDA in msg for msg in mensajes_recibidos)

    msg_p1 = next(m for m in mensajes_recibidos if "Es la parte 1 de 3" in m)
    msg_p2 = next(m for m in mensajes_recibidos if "Es la parte 2 de 3" in m)
    assert "Encabezado del resumen" not in msg_p1
    assert "Encabezado del resumen" in msg_p2


def test_leer_transacciones_por_partes_reintento_por_length():
    """Si una parte devuelve finish_reason='length', se parte en dos y queda completa."""
    texto = "\n".join([f"{i:02d}-05-26 COMERCIO_{i:02d} 1.000,00" for i in range(1, 11)])
    llamadas = 0

    def _simular_create(**kwargs):
        nonlocal llamadas
        llamadas += 1
        user_msg = kwargs["messages"][1]["content"]
        if llamadas == 1:
            return _crear_respuesta_openai('{"transacciones": [{"incompleto":', finish_reason="length")
        parte_texto = user_msg.split("Texto de la parte:\n\n")[-1]
        if "COMERCIO_01" in parte_texto:
            return _crear_respuesta_openai(
                json.dumps({
                    "titular_detectado": "JUAN",
                    "ultimos_4_digitos": "4321",
                    "transacciones": [
                        {"fecha": "2026-05-01", "descripcion": "MITAD_1", "monto": 100.0, "moneda": "ARS"}
                    ],
                })
            )
        return _crear_respuesta_openai(
            json.dumps({
                "transacciones": [
                    {"fecha": "2026-05-06", "descripcion": "MITAD_2", "monto": 200.0, "moneda": "ARS"}
                ],
            })
        )

    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = _simular_create

    with patch("app.services.uso_ia_service.registrar_uso_ia"):
        resultado = leer_transacciones_por_partes(texto, "SYS", "test_length", mock_client)

    assert llamadas == 3
    assert resultado is not None
    assert resultado["titular_detectado"] == "JUAN"
    assert resultado["ultimos_4_digitos"] == "4321"
    assert [t["descripcion"] for t in resultado["transacciones"]] == ["MITAD_1", "MITAD_2"]


def test_leer_transacciones_por_partes_falla_dos_veces_devuelve_none():
    """Si una parte falla en el intento inicial y vuelve a fallar al reintentar, devuelve None."""
    texto = "\n".join([f"{i:02d}-05-26 COMERCIO_{i:02d} 1.000,00" for i in range(1, 7)])

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _crear_respuesta_openai(
        "json roto", finish_reason="stop"
    )

    with patch("app.services.uso_ia_service.registrar_uso_ia"):
        resultado = leer_transacciones_por_partes(texto, "SYS", "test_doble_falla", mock_client)

    assert resultado is None
    assert mock_client.chat.completions.create.call_count == 2


def test_leer_transacciones_por_partes_mas_de_60000_caracteres():
    """Con más de 60.000 caracteres devuelve None sin llamar al cliente de OpenAI."""
    texto_enorme = "A" * 60001
    mock_client = MagicMock()

    with patch("app.services.uso_ia_service.registrar_uso_ia") as mock_uso:
        resultado = leer_transacciones_por_partes(texto_enorme, "SYS", "test_60k", mock_client)

    assert resultado is None
    mock_client.chat.completions.create.assert_not_called()
    mock_uso.assert_not_called()


def test_parser_generico_texto_9000_chars_none_y_cuota_invalida():
    """
    Verifica en parser_generico:
    - Texto de ~9.000 caracteres: no se pierde ninguna transacción simulada.
    - Cuando la IA devuelve None: confianza 0.0 y sin transacciones.
    - Cuota 9 de 3: entra sin cuotas en lugar de perderse o quedar 9/9.
    """
    renglones = [
        f"10/05/2026 COMERCIO_{i:03d} " + ("D" * 60) + f" {i * 100},00"
        for i in range(1, 105)
    ]
    texto_largo = "TITULAR: JUAN PEREZ\n" + "\n".join(renglones)
    assert len(texto_largo) >= 9000

    mock_page = MagicMock()
    mock_page.extract_text.return_value = texto_largo
    mock_pdf = MagicMock()
    mock_pdf.__enter__.return_value = mock_pdf
    mock_pdf.pages = [mock_page]

    # 1. Caso largo (~9.000 chars): cada parte devuelve sus transacciones simuladas
    def _create_por_parte(**kwargs):
        user_msg = kwargs["messages"][1]["content"]
        # Detectar qué parte pide el mensaje
        import re as _re
        m_parte = _re.search(r"Es la parte (\d+) de (\d+)", user_msg)
        idx = int(m_parte.group(1)) if m_parte else 1
        payload = {
            "titular_detectado": "JUAN PEREZ",
            "ultimos_4_digitos": "5678",
            "transacciones": [
                {
                    "fecha": "2026-05-10",
                    "descripcion": f"CONSUMO_PARTE_{idx}_A",
                    "monto": 1000.0 + idx,
                    "moneda": "ARS",
                    "cuota_actual": None,
                    "cuota_total": None,
                    "es_cargo_bancario": False,
                },
                {
                    "fecha": "2026-05-11",
                    "descripcion": f"CONSUMO_PARTE_{idx}_B",
                    "monto": 2000.0 + idx,
                    "moneda": "USD",
                    "cuota_actual": 9 if idx == 1 else None,
                    "cuota_total": 3 if idx == 1 else None,
                    "es_cargo_bancario": False,
                },
            ],
        }
        return _crear_respuesta_openai(json.dumps(payload))

    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = _create_por_parte

    partes_totales = len(partir_texto(texto_largo, max_caracteres=2500))
    assert partes_totales >= 4

    with (
        patch("pdfplumber.open", return_value=mock_pdf),
        patch("app.services.importacion.parser_generico.get_openai_client", return_value=mock_client),
        patch("app.services.uso_ia_service.registrar_uso_ia"),
    ):
        res = parsear_generico(b"dummy pdf bytes")

    assert res.confianza == 0.5
    assert len(res.transacciones) == partes_totales * 2
    assert res.transacciones[0].descripcion == "CONSUMO_PARTE_1_A"
    assert res.transacciones[-1].descripcion == f"CONSUMO_PARTE_{partes_totales}_B"

    # Cuota 9 de 3 entra sin cuotas
    tx_cuota_invalida = res.transacciones[1]
    assert tx_cuota_invalida.descripcion == "CONSUMO_PARTE_1_B"
    assert tx_cuota_invalida.cuota_actual is None
    assert tx_cuota_invalida.cuota_total is None

    # 2. Caso None (falla lectura_ia): confianza 0.0 y sin transacciones
    with (
        patch("pdfplumber.open", return_value=mock_pdf),
        patch("app.services.importacion.parser_generico.get_openai_client", return_value=MagicMock()),
        patch("app.services.importacion.parser_generico.leer_transacciones_por_partes", return_value=None),
    ):
        res_none = parsear_generico(b"dummy pdf bytes")

    assert res_none.confianza == 0.0
    assert res_none.transacciones == []


def test_parser_bna_mastercard_none_y_cuota_invalida():
    """Verifica que BNA Mastercard conserve metadatos ante None y limpie cuotas inválidas."""
    texto_bna = (
        "GOMEZ CARLOS ALBERTO HOJA 1/2\n"
        "Cierre Anterior : 23-Abr-26\n"
        "Estado de cuenta al : 21-May-26\n"
        "13-May-26 ELECTRO TIENDA 70445,86\n"
    )
    mock_page = MagicMock()
    mock_page.extract_text.return_value = texto_bna
    mock_pdf = MagicMock()
    mock_pdf.__enter__.return_value = mock_pdf
    mock_pdf.pages = [mock_page]

    with (
        patch("pdfplumber.open", return_value=mock_pdf),
        patch("app.services.importacion.parser_bna_mastercard.get_openai_client", return_value=MagicMock()),
        patch("app.services.importacion.parser_bna_mastercard.leer_transacciones_por_partes", return_value=None),
    ):
        res_none = parsear_bna_mastercard(b"dummy pdf bytes")

    assert res_none.confianza == 0.0
    assert res_none.transacciones == []
    assert res_none.titular_detectado == "GOMEZ CARLOS ALBERTO"
    assert res_none.periodo_desde == date(2026, 4, 23)
    assert res_none.periodo_hasta == date(2026, 5, 21)

    payload_cuota_invalida = {
        "titular_detectado": None,
        "ultimos_4_digitos": None,
        "transacciones": [
            {
                "fecha": "2026-05-13",
                "descripcion": "ELECTRO TIENDA",
                "monto": 70445.86,
                "moneda": "ARS",
                "cuota_actual": 9,
                "cuota_total": 3,
                "es_cargo_bancario": False,
                "titular_seccion": "GOMEZ CARLOS ALBERTO",
            }
        ],
    }
    with (
        patch("pdfplumber.open", return_value=mock_pdf),
        patch("app.services.importacion.parser_bna_mastercard.get_openai_client", return_value=MagicMock()),
        patch(
            "app.services.importacion.parser_bna_mastercard.leer_transacciones_por_partes",
            return_value=payload_cuota_invalida,
        ),
    ):
        res_ok = parsear_bna_mastercard(b"dummy pdf bytes")

    assert len(res_ok.transacciones) == 1
    assert res_ok.transacciones[0].cuota_actual is None
    assert res_ok.transacciones[0].cuota_total is None
