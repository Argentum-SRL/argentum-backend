# -*- coding: utf-8 -*-
"""
tests/test_lectura_documentos.py
Pruebas unitarias de lectura robusta de fotos y PDFs en WhatsApp (secciones 2 a 7).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from PIL import Image

import pytest

from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.etapa_entrada import procesar_entrada_medios_y_texto
from app.routers.whatsapp.extraccion_documento import (
    ESQUEMA_EXTRACCION,
    MovimientoExtraido,
    ResultadoExtraccion,
    _procesar_y_validar_respuesta_extraccion,
    extraer_movimientos_de_imagen,
    nombre_es_usuario,
)
from app.routers.whatsapp.lote_documento import formatear_lineas_omitidos
from app.routers.whatsapp.pdf_documento import (
    fechas_en_texto,
    montos_con_punto_en_texto,
    montos_en_texto,
    verificar_extraccion_contra_texto,
)

HOY_FIJO = date(2026, 10, 15)


def _mov_base(**overrides) -> dict:
    base = {
        "fecha": HOY_FIJO.isoformat(),
        "monto": 1000.0,
        "moneda": "ARS",
        "descripcion": "Comercio Prueba",
        "sentido": "egreso",
        "categoria": None,
        "tipo_operacion": None,
        "medio_pago": None,
        "estado": None,
        "contraparte_es_usuario": False,
    }
    base.update(overrides)
    return base


def _data_base(**overrides) -> dict:
    base = {
        "legible": True,
        "documento_tipo": "ticket_compra",
        "pais": "AR",
        "total_visible": True,
        "total_a_pagar": None,
        "saldo_anterior": None,
        "cargos_periodo": None,
        "transferencia": None,
        "billetera_texto": None,
        "vencimiento": None,
        "movimientos": [_mov_base()],
        "cuotas": [],
    }
    base.update(overrides)
    return base


def _ctx_entrada(msg_type: str, msg: dict) -> ContextoMensaje:
    usuario = SimpleNamespace(id=uuid4(), nombre="Ana", apellido="Prueba")
    return ContextoMensaje(
        datos_mensaje={},
        msg=msg,
        wamid=f"wamid_{uuid4().hex[:8]}",
        from_number="5491155550001",
        msg_type=msg_type,
        t_inicio=0.0,
        db=MagicMock(),
        usuario=usuario,
    )


def test_esquema_extraccion_nuevas_claves_y_orden():
    """El esquema suma resumen_tarjeta, las 6 claves nuevas en orden y moneda con OTRA."""
    schema = ESQUEMA_EXTRACCION["json_schema"]["schema"]
    props = schema["properties"]
    assert props["documento_tipo"]["enum"] == [
        "ticket_compra",
        "comprobante_transferencia",
        "factura_servicio",
        "captura_actividad",
        "resumen_tarjeta",
        "prestamo",
        "otro",
    ]
    claves = list(props.keys())
    idx_tipo = claves.index("documento_tipo")
    assert claves[idx_tipo + 1 : idx_tipo + 8] == [
        "pais",
        "moneda_escrita",
        "total_visible",
        "total_a_pagar",
        "saldo_anterior",
        "cargos_periodo",
        "transferencia",
    ]
    assert set(schema["required"]) == set(props.keys())
    assert props["transferencia"]["required"] == ["origen", "destino"]
    assert props["transferencia"]["additionalProperties"] is False
    mon_prop = props["movimientos"]["items"]["properties"]["moneda"]
    assert mon_prop["enum"] == ["ARS", "USD", "OTRA"]


def test_nombre_es_usuario_positivos_negativos_y_none():
    """nombre_es_usuario reconoce inicial/apellido invertido y descarta otros apellidos."""
    assert nombre_es_usuario("Ana P.", "Ana Prueba") is True
    assert nombre_es_usuario("PRUEBA ANA MARIA", "Ana Prueba") is True
    assert nombre_es_usuario("Ana Prueba", "Ana Prueba") is True
    assert nombre_es_usuario("Ana Pérez", "Ana Prueba") is False
    assert nombre_es_usuario("Julián Marbella", "Ana Prueba") is False
    assert nombre_es_usuario("Ana Prueba", "Ana") is None
    assert nombre_es_usuario("", "Ana Prueba") is None
    assert nombre_es_usuario("12345", "Ana Prueba") is None


def test_orden_resumen_tarjeta_y_total_visible():
    """resumen_tarjeta sale antes de legible; total_visible False aplica solo a ticket/factura/transferencia."""
    res_resumen, err_resumen = _procesar_y_validar_respuesta_extraccion(
        _data_base(legible=False, documento_tipo="resumen_tarjeta", movimientos=[]),
        None,
        HOY_FIJO,
    )
    assert res_resumen is None
    assert err_resumen == "RESUMEN_TARJETA"

    res_ileg, err_ileg = _procesar_y_validar_respuesta_extraccion(
        _data_base(legible=False, documento_tipo="ticket_compra", movimientos=[]),
        None,
        HOY_FIJO,
    )
    assert res_ileg is None
    assert err_ileg == "ILEGIBLE"

    for tipo_sin_total in ("ticket_compra", "factura_servicio", "comprobante_transferencia"):
        res_st, err_st = _procesar_y_validar_respuesta_extraccion(
            _data_base(documento_tipo=tipo_sin_total, total_visible=False),
            None,
            HOY_FIJO,
        )
        assert res_st is None
        assert err_st == "SIN_TOTAL"

    res_cap, err_cap = _procesar_y_validar_respuesta_extraccion(
        _data_base(documento_tipo="captura_actividad", total_visible=False),
        None,
        HOY_FIJO,
    )
    assert err_cap is None
    assert res_cap is not None
    assert len(res_cap.movimientos) == 1


def test_miles_tres_decimales_si_y_no():
    """Montos con exactamente 3 decimales se multiplican por 1000; 2 decimales quedan igual."""
    data = _data_base(
        movimientos=[
            _mov_base(monto=1.662, descripcion="Panadería"),
            _mov_base(monto=1662.50, descripcion="Café"),
        ]
    )
    res, err = _procesar_y_validar_respuesta_extraccion(data, None, HOY_FIJO)
    assert err is None
    assert res is not None
    assert res.movimientos[0].monto == Decimal("1662")
    assert res.movimientos[1].monto == Decimal("1662.50")

    # También corrige cuotas con 3 decimales
    data_cuota = _data_base(
        documento_tipo="factura_servicio",
        vencimiento="2026-10-20",
        movimientos=[_mov_base(monto=5.432)],
        cuotas=[{"vencimiento": "2026-10-20", "monto": 5.432}],
    )
    res_c, err_c = _procesar_y_validar_respuesta_extraccion(data_cuota, None, HOY_FIJO)
    assert err_c is None
    assert res_c is not None
    assert res_c.cuotas[0].monto == Decimal("5432")
    assert res_c.movimientos[0].monto == Decimal("5432")


def test_moneda_por_pais_y_otra_moneda():
    """ES+USD y MX+ARS omiten como otra_moneda; US+ARS pasa a USD; AR+ARS queda."""
    # ES + USD -> otra_moneda (incluso en factura_servicio)
    res_es, err_es = _procesar_y_validar_respuesta_extraccion(
        _data_base(
            documento_tipo="factura_servicio",
            pais=" es ",
            movimientos=[_mov_base(moneda="USD", descripcion="Iberdrola")],
        ),
        None,
        HOY_FIJO,
    )
    assert err_es is None and res_es is not None
    assert res_es.movimientos == []
    assert len(res_es.omitidos) == 1
    assert res_es.omitidos[0]["motivo"] == "otra_moneda"

    # MX + ARS -> otra_moneda (también bloquea rendimientos)
    res_mx, err_mx = _procesar_y_validar_respuesta_extraccion(
        _data_base(
            pais="MX",
            movimientos=[_mov_base(moneda="ARS", sentido="rendimiento", descripcion="Oxxo")],
        ),
        None,
        HOY_FIJO,
    )
    assert err_mx is None and res_mx is not None
    assert res_mx.movimientos == []
    assert res_mx.rendimientos == []
    assert res_mx.omitidos[0]["motivo"] == "otra_moneda"

    # US + ARS -> USD
    res_us, err_us = _procesar_y_validar_respuesta_extraccion(
        _data_base(pais="US", movimientos=[_mov_base(moneda="ARS", descripcion="Target")]),
        None,
        HOY_FIJO,
    )
    assert err_us is None and res_us is not None
    assert len(res_us.movimientos) == 1
    assert res_us.movimientos[0].moneda == "USD"
    assert res_us.omitidos == []

    # AR + ARS -> ARS queda
    res_ar, err_ar = _procesar_y_validar_respuesta_extraccion(
        _data_base(pais="AR", movimientos=[_mov_base(moneda="ARS", descripcion="Coto")]),
        None,
        HOY_FIJO,
    )
    assert err_ar is None and res_ar is not None
    assert len(res_ar.movimientos) == 1
    assert res_ar.movimientos[0].moneda == "ARS"
    assert res_ar.omitidos == []


def test_transferencias_ingreso_pase_propio_egreso_y_sin_cambio():
    """Reglas de transferencia según coincidencia de origen/destino con el usuario."""
    # Caso obligatorio 1: destino es usuario, IA había puesto egreso + contraparte True -> ingreso de Julián Marbella
    data_ing = _data_base(
        documento_tipo="comprobante_transferencia",
        transferencia={"origen": "Julián Marbella", "destino": "Ana Prueba"},
        movimientos=[
            _mov_base(
                sentido="egreso",
                descripcion="Ana Prueba",
                contraparte_es_usuario=True,
            )
        ],
    )
    res_ing, err_ing = _procesar_y_validar_respuesta_extraccion(
        data_ing, None, HOY_FIJO, nombre_usuario="Ana Prueba"
    )
    assert err_ing is None and res_ing is not None
    assert res_ing.omitidos == []
    assert len(res_ing.movimientos) == 1
    assert res_ing.movimientos[0].sentido == "ingreso"
    assert res_ing.movimientos[0].descripcion == "Julián Marbella"
    assert res_ing.movimientos[0].contraparte_es_usuario is False

    # Caso obligatorio 2: ambos son usuario -> omitido pase_propio
    data_pase = _data_base(
        documento_tipo="comprobante_transferencia",
        transferencia={"origen": "PRUEBA ANA MARIA", "destino": "Ana Prueba"},
        movimientos=[
            _mov_base(
                sentido="egreso",
                descripcion="Ana Prueba",
                contraparte_es_usuario=False,
            )
        ],
    )
    res_pase, err_pase = _procesar_y_validar_respuesta_extraccion(
        data_pase, None, HOY_FIJO, nombre_usuario="Ana Prueba"
    )
    assert err_pase is None and res_pase is not None
    assert res_pase.movimientos == []
    assert len(res_pase.omitidos) == 1
    assert res_pase.omitidos[0]["motivo"] == "pase_propio"

    # Solo origen es usuario -> egreso hacia destino
    data_egr = _data_base(
        documento_tipo="comprobante_transferencia",
        transferencia={"origen": "Ana P.", "destino": "Carlos Gómez"},
        movimientos=[
            _mov_base(sentido="ingreso", descripcion="Ana P.", contraparte_es_usuario=True)
        ],
    )
    res_egr, err_egr = _procesar_y_validar_respuesta_extraccion(
        data_egr, None, HOY_FIJO, nombre_usuario="Ana Prueba"
    )
    assert err_egr is None and res_egr is not None
    assert res_egr.omitidos == []
    assert res_egr.movimientos[0].sentido == "egreso"
    assert res_egr.movimientos[0].descripcion == "Carlos Gómez"

    # Ninguno coincide (Ana Pérez != Ana Prueba) -> queda como vino
    data_otro = _data_base(
        documento_tipo="comprobante_transferencia",
        transferencia={"origen": "Ana Pérez", "destino": "Carlos Gómez"},
        movimientos=[
            _mov_base(sentido="egreso", descripcion="Carlos Gómez", contraparte_es_usuario=False)
        ],
    )
    res_otro, err_otro = _procesar_y_validar_respuesta_extraccion(
        data_otro, None, HOY_FIJO, nombre_usuario="Ana Prueba"
    )
    assert err_otro is None and res_otro is not None
    assert res_otro.movimientos[0].sentido == "egreso"
    assert res_otro.movimientos[0].descripcion == "Carlos Gómez"


def test_saldo_anterior_resta_y_verificacion_en_texto():
    """factura_servicio sin cuotas resta saldo_anterior; verificar pasa con ambos en texto y falla si falta uno."""
    data = _data_base(
        documento_tipo="factura_servicio",
        total_a_pagar=21089.09,
        saldo_anterior=20102.08,
        movimientos=[_mov_base(monto=21089.09, descripcion="Aguas")],
    )
    res, err = _procesar_y_validar_respuesta_extraccion(data, None, HOY_FIJO)
    assert err is None and res is not None
    assert res.movimientos[0].monto == Decimal("987.01")
    assert res.total_documento == Decimal("21089.09")
    assert res.saldo_anterior == Decimal("20102.08")

    texto_completo = "Total a pagar $ 21.089,09\nSaldo anterior $ 20.102,08\n"
    texto_sin_saldo = "Total a pagar $ 21.089,09\n"
    texto_sin_total = "Saldo anterior $ 20.102,08\n"
    assert verificar_extraccion_contra_texto(res, texto_completo) is True
    assert verificar_extraccion_contra_texto(res, texto_sin_saldo) is False
    assert verificar_extraccion_contra_texto(res, texto_sin_total) is False

    # Caso que NO aplica: saldo_anterior == 0 -> no modifica ni carga campos
    data_sin = _data_base(
        documento_tipo="factura_servicio",
        total_a_pagar=21089.09,
        saldo_anterior=0,
        movimientos=[_mov_base(monto=21089.09, descripcion="Aguas")],
    )
    res_sin, err_sin = _procesar_y_validar_respuesta_extraccion(data_sin, None, HOY_FIJO)
    assert err_sin is None and res_sin is not None
    assert res_sin.movimientos[0].monto == Decimal("21089.09")
    assert res_sin.total_documento is None
    assert res_sin.saldo_anterior is None


def test_extraer_movimientos_de_imagen_prepara_y_envia_imagenes_extra():
    """extraer_movimientos_de_imagen llama a preparar_imagen antes del tope de 5 MB y envía imagenes_extra."""
    img = Image.new("RGB", (100, 80), color=(10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    jpg_bytes = buf.getvalue()

    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content=json.dumps(_data_base())))]
    mock_resp.usage.prompt_tokens = 10
    mock_resp.usage.completion_tokens = 10

    with patch("app.routers.whatsapp.extraccion_documento.get_openai_client") as mock_oai, \
         patch("app.services.uso_ia_service.registrar_uso_ia"):
        mock_client = MagicMock()
        mock_oai.return_value = mock_client
        mock_client.chat.completions.create.return_value = mock_resp

        res, err = extraer_movimientos_de_imagen(
            jpg_bytes,
            mime_type="image/png",  # preparar_imagen lo corrige a image/jpeg
            imagenes_extra=[jpg_bytes],
        )

    assert err is None and res is not None
    _, kwargs = mock_client.chat.completions.create.call_args
    user_content = kwargs["messages"][1]["content"]
    assert len(user_content) == 3
    assert user_content[0]["type"] == "image_url"
    assert user_content[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert user_content[1]["type"] == "image_url"
    assert user_content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert user_content[2]["type"] == "text"


def test_pdf_montos_fechas_y_verificar_sin_movimientos():
    """Reglas de sección 5: montos nuevos, 15.000 sin signo, fechas nuevas y verificar sin movimientos."""
    texto = "Total $ 15.000\nSubtotal 1,234.56\nOtro 456.78\nUSD 250\nU$S 1,200\nSin signo 15.000\n"
    assert montos_con_punto_en_texto(texto) == {Decimal("1234.56"), Decimal("456.78")}
    montos = montos_en_texto(texto) | montos_con_punto_en_texto(texto)
    assert Decimal("15000") in montos
    assert Decimal("1234.56") in montos
    assert Decimal("456.78") in montos
    assert Decimal("250") in montos
    assert Decimal("1200") in montos

    # "15.000" sin signo de moneda no es monto
    assert montos_en_texto("Cantidad de puntos 15.000 acumulados") == set()
    # Con decimales después no agrega el entero
    assert Decimal("15000") not in montos_en_texto("Total $ 15.000,50")

    fechas = fechas_en_texto(
        "Emitida el 12 de enero de 2026, vence 15/02/26, corte 2026-03-20, "
        "otro 05 set 2026 y 06-sep-26 y 08 ene 2026"
    )
    assert date(2026, 1, 12) in fechas
    assert date(2026, 2, 15) in fechas
    assert date(2026, 3, 20) in fechas
    assert date(2026, 9, 5) in fechas
    assert date(2026, 9, 6) in fechas
    assert date(2026, 1, 8) in fechas
    assert fechas_en_texto("Fecha inválida 31 de febrero de 2026") == set()

    # verificar sin movimientos: True con omitidos, True con rendimientos verificados, False si vacío o rendimiento ausente
    res_omit = ResultadoExtraccion(
        documento_tipo="ticket_compra",
        movimientos=[],
        billetera_texto=None,
        vencimiento=None,
        omitidos=[{"motivo": "otra_moneda", "descripcion": "Café", "monto": Decimal("12"), "moneda": "OTRA"}],
    )
    assert verificar_extraccion_contra_texto(res_omit, "Sin montos ARS") is True

    res_rend = ResultadoExtraccion(
        documento_tipo="captura_actividad",
        movimientos=[],
        billetera_texto="Mercado Pago",
        vencimiento=None,
        rendimientos=[
            MovimientoExtraido(
                fecha=HOY_FIJO,
                monto=Decimal("312.40"),
                moneda="ARS",
                descripcion="Rendimientos",
                sentido="rendimiento",
                categoria=None,
            )
        ],
    )
    assert verificar_extraccion_contra_texto(res_rend, "Rendimientos $ 312,40") is True
    assert verificar_extraccion_contra_texto(res_rend, "Rendimientos $ 999,00") is False

    res_vacio = ResultadoExtraccion(
        documento_tipo="otro",
        movimientos=[],
        billetera_texto=None,
        vencimiento=None,
    )
    assert verificar_extraccion_contra_texto(res_vacio, "Total $ 15.000") is False


def test_etapa_entrada_errores_foto_y_pdf():
    """Textos exactos de RESUMEN_TARJETA y SIN_TOTAL en foto y PDF."""
    # Foto RESUMEN_TARJETA
    ctx_f_res = _ctx_entrada("image", {"image": {"id": "m1", "mime_type": "image/jpeg"}})
    with patch("app.routers.whatsapp.etapa_entrada._descargar_medio_meta", return_value=(b"img", "image/jpeg")), \
         patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
         patch("app.routers.whatsapp.etapa_entrada.obtener_categorias_permitidas", return_value=[]), \
         patch("app.routers.whatsapp.etapa_entrada.extraer_movimientos_de_imagen", return_value=(None, "RESUMEN_TARJETA")), \
         patch("app.services.whatsapp_service.enviar_whatsapp") as mock_env:
        procesar_entrada_medios_y_texto(ctx_f_res)
    assert mock_env.call_args[0][1] == "El pago del resumen se carga en miargentum.com, no por acá."
    assert ctx_f_res.terminado is True

    # Foto SIN_TOTAL
    ctx_f_st = _ctx_entrada("image", {"image": {"id": "m2", "mime_type": "image/jpeg"}})
    with patch("app.routers.whatsapp.etapa_entrada._descargar_medio_meta", return_value=(b"img", "image/jpeg")), \
         patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
         patch("app.routers.whatsapp.etapa_entrada.obtener_categorias_permitidas", return_value=[]), \
         patch("app.routers.whatsapp.etapa_entrada.extraer_movimientos_de_imagen", return_value=(None, "SIN_TOTAL")), \
         patch("app.services.whatsapp_service.enviar_whatsapp") as mock_env:
        procesar_entrada_medios_y_texto(ctx_f_st)
    assert mock_env.call_args[0][1] == "No se ve el total en la foto. Mandame otra donde se vea, o escribime el gasto."
    assert ctx_f_st.terminado is True

    # PDF RESUMEN_TARJETA
    ctx_p_res = _ctx_entrada(
        "document", {"document": {"id": "m3", "mime_type": "application/pdf", "filename": "resumen.pdf"}}
    )
    with patch("app.routers.whatsapp.media.descargar_documento_meta", return_value=(b"%PDF", "application/pdf", None)), \
         patch("app.routers.whatsapp.pdf_documento.leer_texto_pdf", return_value=("texto largo pdf " * 10, None)), \
         patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
         patch("app.routers.whatsapp.etapa_entrada.obtener_categorias_permitidas", return_value=[]), \
         patch("app.routers.whatsapp.extraccion_documento.extraer_movimientos_de_texto_pdf", return_value=(None, "RESUMEN_TARJETA")), \
         patch("app.services.whatsapp_service.enviar_whatsapp") as mock_env:
        procesar_entrada_medios_y_texto(ctx_p_res)
    assert mock_env.call_args[0][1] == "El pago del resumen se carga en miargentum.com, no por acá."
    assert ctx_p_res.terminado is True

    # PDF SIN_TOTAL
    ctx_p_st = _ctx_entrada(
        "document", {"document": {"id": "m4", "mime_type": "application/pdf", "filename": "ticket.pdf"}}
    )
    with patch("app.routers.whatsapp.media.descargar_documento_meta", return_value=(b"%PDF", "application/pdf", None)), \
         patch("app.routers.whatsapp.pdf_documento.leer_texto_pdf", return_value=("texto largo pdf " * 10, None)), \
         patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
         patch("app.routers.whatsapp.etapa_entrada.obtener_categorias_permitidas", return_value=[]), \
         patch("app.routers.whatsapp.extraccion_documento.extraer_movimientos_de_texto_pdf", return_value=(None, "SIN_TOTAL")), \
         patch("app.services.whatsapp_service.enviar_whatsapp") as mock_env:
        procesar_entrada_medios_y_texto(ctx_p_st)
    assert mock_env.call_args[0][1] == "No encontré el total en el PDF. Escribime el gasto."
    assert ctx_p_st.terminado is True


def test_etapa_entrada_pdf_escaneado_y_documento_imagen_y_docx():
    """PDF escaneado se lee como foto; document image/jpeg llama al lector de fotos; docx responde lo de hoy."""
    ext_ok = ResultadoExtraccion(
        documento_tipo="ticket_compra",
        movimientos=[
            MovimientoExtraido(
                fecha=HOY_FIJO,
                monto=Decimal("5000"),
                moneda="ARS",
                descripcion="Kiosco",
                sentido="egreso",
                categoria=None,
            )
        ],
        billetera_texto=None,
        vencimiento=None,
        total_vistos=1,
    )

    # 1. PDF escaneado exitoso: usa paginas_pdf_a_imagenes y extraer_movimientos_de_imagen, sin verificar_extraccion_contra_texto
    ctx_scan = _ctx_entrada(
        "document", {"document": {"id": "m5", "mime_type": "application/pdf", "filename": "scan.pdf"}}
    )
    with patch("app.routers.whatsapp.media.descargar_documento_meta", return_value=(b"%PDF-scan", "application/pdf", None)), \
         patch("app.routers.whatsapp.pdf_documento.leer_texto_pdf", return_value=(None, "SIN_TEXTO")), \
         patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
         patch("app.routers.whatsapp.etapa_entrada.obtener_categorias_permitidas", return_value=[]), \
         patch("app.routers.whatsapp.imagen_documento.paginas_pdf_a_imagenes", return_value=[b"p1", b"p2"]), \
         patch("app.routers.whatsapp.extraccion_documento.extraer_movimientos_de_imagen", return_value=(ext_ok, None)) as mock_img_pdf, \
         patch("app.routers.whatsapp.pdf_documento.verificar_extraccion_contra_texto") as mock_verif:
        procesar_entrada_medios_y_texto(ctx_scan)
    assert ctx_scan.terminado is False
    assert ctx_scan.extraccion is ext_ok
    assert ctx_scan.es_pdf is True
    assert mock_img_pdf.call_count == 1
    assert mock_img_pdf.call_args.args == (b"p1", "image/jpeg")
    assert mock_img_pdf.call_args.kwargs["imagenes_extra"] == [b"p2"]
    mock_verif.assert_not_called()

    # 2. PDF escaneado sin páginas renderizadas -> texto exacto de PDF ilegible
    ctx_scan_fail = _ctx_entrada(
        "document", {"document": {"id": "m6", "mime_type": "application/pdf", "filename": "scan.pdf"}}
    )
    with patch("app.routers.whatsapp.media.descargar_documento_meta", return_value=(b"%PDF-scan", "application/pdf", None)), \
         patch("app.routers.whatsapp.pdf_documento.leer_texto_pdf", return_value=(None, "SIN_TEXTO")), \
         patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
         patch("app.routers.whatsapp.etapa_entrada.obtener_categorias_permitidas", return_value=[]), \
         patch("app.routers.whatsapp.imagen_documento.paginas_pdf_a_imagenes", return_value=[]), \
         patch("app.services.whatsapp_service.enviar_whatsapp") as mock_env:
        procesar_entrada_medios_y_texto(ctx_scan_fail)
    assert mock_env.call_args[0][1] == "No pude leer el PDF. Mandame una captura o los datos en texto."
    assert ctx_scan_fail.terminado is True

    # 3. Document image/jpeg llama al lector de fotos
    ctx_doc_img = _ctx_entrada(
        "document",
        {"document": {"id": "m7", "mime_type": "image/jpeg", "filename": "ticket.jpg", "caption": "cena"}},
    )
    with patch("app.routers.whatsapp.media.descargar_documento_meta", return_value=(b"jpg_bytes", "image/jpeg", None)) as mock_desc, \
         patch("app.services.uso_ia_service.verificar_cupo_ia", return_value=(True, None)), \
         patch("app.routers.whatsapp.etapa_entrada.obtener_categorias_permitidas", return_value=[]), \
         patch("app.routers.whatsapp.etapa_entrada.extraer_movimientos_de_imagen", return_value=(ext_ok, None)) as mock_lector:
        procesar_entrada_medios_y_texto(ctx_doc_img)
    assert mock_desc.call_args.kwargs["max_bytes"] == 10 * 1024 * 1024
    assert mock_lector.call_count == 1
    assert ctx_doc_img.extraccion is ext_ok
    assert ctx_doc_img.es_imagen is True
    assert ctx_doc_img.es_pdf is False

    # 4. Document image/jpeg con TAMANO_EXCEDIDO responde texto de foto pesada
    ctx_doc_grande = _ctx_entrada(
        "document",
        {"document": {"id": "m8", "mime_type": "image/jpeg", "filename": "grande.jpg"}},
    )
    with patch("app.routers.whatsapp.media.descargar_documento_meta", return_value=(None, None, "TAMANO_EXCEDIDO")), \
         patch("app.services.whatsapp_service.enviar_whatsapp") as mock_env:
        procesar_entrada_medios_y_texto(ctx_doc_grande)
    assert mock_env.call_args[0][1] == "La foto es muy pesada (máximo 5 MB). Mandá una más liviana."
    assert ctx_doc_grande.terminado is True

    # 5. Document .docx responde lo de hoy
    ctx_docx = _ctx_entrada(
        "document",
        {
            "document": {
                "id": "m9",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "filename": "factura.docx",
            }
        },
    )
    with patch("app.services.whatsapp_service.enviar_whatsapp") as mock_env:
        procesar_entrada_medios_y_texto(ctx_docx)
    assert mock_env.call_args[0][1] == "Por ahora leo comprobantes en PDF o en foto. Mandame el PDF o una captura."
    assert ctx_docx.terminado is True


def test_formatear_lineas_omitidos_otra_moneda_singular_plural_y_orden():
    """Regla 7: otra_moneda en singular y plural, sin monto, después de tarjeta y antes de no_aprobado."""
    omitidos_sing = [
        {"motivo": "credito", "descripcion": "Meli+", "monto": Decimal("20990"), "moneda": "ARS"},
        {"motivo": "otra_moneda", "descripcion": "Cafetería Madrid", "monto": Decimal("18.50"), "moneda": "OTRA"},
        {"motivo": "no_aprobado", "descripcion": "Kiosco", "monto": Decimal("1500"), "moneda": "ARS"},
    ]
    assert formatear_lineas_omitidos(omitidos_sing) == [
        "Salteé un pago con tarjeta. Mandámelo escrito, con la tarjeta y las cuotas:",
        "- Meli+ $20.990",
        "Salteé uno en otra moneda. Mandámelo escrito, en pesos o en dólares:",
        "- Cafetería Madrid",
        "Salteé uno que no figura como aprobado.",
    ]

    omitidos_plur = [
        {"motivo": "otra_moneda", "descripcion": "Cafetería Madrid", "monto": Decimal("18.50"), "moneda": "OTRA"},
        {"motivo": "otra_moneda", "descripcion": "Metro Barcelona", "monto": Decimal("2.40"), "moneda": "OTRA"},
    ]
    assert formatear_lineas_omitidos(omitidos_plur) == [
        "Salteé 2 en otra moneda. Mandámelos escritos, en pesos o en dólares:",
        "- Cafetería Madrid",
        "- Metro Barcelona",
    ]

    # Caso sin otra_moneda
    assert formatear_lineas_omitidos(
        [{"motivo": "no_aprobado", "descripcion": "Kiosco", "monto": Decimal("100"), "moneda": "ARS"}]
    ) == ["Salteé uno que no figura como aprobado."]


def test_prestamo_y_deuda_informada_aparte():
    """Un préstamo no es un ingreso; la deuda informada aparte del total no se resta."""
    from app.core.reglas_texto_wpp import problemas_texto_wpp
    from app.routers.whatsapp.etapa_entrada import TEXTO_PRESTAMO
    from app.routers.whatsapp.extraccion_documento import (
        _procesar_y_validar_respuesta_extraccion as procesar,
    )

    assert problemas_texto_wpp(TEXTO_PRESTAMO) == []
    hoy = date(2026, 12, 23)
    assert procesar({"legible": True, "documento_tipo": "prestamo"}, None, hoy) == (None, "PRESTAMO")

    def factura(total, saldo, cargos):
        res, err = procesar(
            {
                "legible": True, "documento_tipo": "factura_servicio", "pais": "AR",
                "total_visible": True, "total_a_pagar": total, "saldo_anterior": saldo,
                "cargos_periodo": cargos, "transferencia": None, "vencimiento": None,
                "movimientos": [{"monto": total, "moneda": "ARS", "descripcion": "Gas",
                                 "sentido": "egreso", "fecha": None}],
                "cuotas": [],
            },
            None, hoy,
        )
        assert err is None
        return res.movimientos[0].monto

    assert factura(32680, 11580, 21100) == Decimal("21100")
    assert factura(10009.68, 2329.86, 10009.68) == Decimal("10009.68")
    # 6.633.891,16 mal leído como 6633.8916 no se resta
    assert factura(57107.4, 6633.8916, None) == Decimal("57107.4")


def test_vencimiento_dia_mes_y_dos_vencimientos_del_mismo_total():
    """08/05/2024 no es 5 de agosto; dos vencimientos del mismo total con deuda no son cuotas."""
    from app.routers.whatsapp.extraccion_documento import (
        _procesar_y_validar_respuesta_extraccion as procesar,
        corregir_dia_mes,
    )

    assert corregir_dia_mes(date(2024, 8, 5), "08/05/2024") == date(2024, 5, 8)
    assert corregir_dia_mes(date(2024, 5, 8), "08/05/2024") == date(2024, 5, 8)
    assert corregir_dia_mes(date(2024, 5, 9), "08/05/2024") == date(2024, 5, 9)
    assert corregir_dia_mes(date(2024, 8, 5), None) == date(2024, 8, 5)

    datos = {
        "legible": True, "documento_tipo": "factura_servicio", "pais": "AR", "total_visible": True,
        "total_a_pagar": 21665.03, "saldo_anterior": 9393.02, "cargos_periodo": 12272.01,
        "vencimiento": "2022-12-07",
        "movimientos": [{"monto": 21665.03, "moneda": "ARS", "descripcion": "Personal",
                         "sentido": "egreso", "fecha": None}],
        "cuotas": [{"vencimiento": "2022-12-07", "monto": 21665.03},
                   {"vencimiento": "2022-12-14", "monto": 21665.03}],
    }
    res, err = procesar(datos, None, date(2022, 12, 1))
    assert err is None
    assert (res.movimientos[0].monto, res.cuotas) == (Decimal("12272.01"), [])
    assert res.vencimiento == date(2022, 12, 7)
    # Con el día y el mes cambiados el vencimiento no se pierde
    datos.update(vencimiento="2022-07-12", vencimiento_impreso="07/12/2022")
    datos["cuotas"][0]["vencimiento"] = "2022-07-12"
    res, _ = procesar(datos, None, date(2022, 12, 1))
    assert (res.vencimiento, res.cuotas) == (date(2022, 12, 7), [])
    # Dos cuotas de verdad quedan
    datos.update(saldo_anterior=None, cargos_periodo=None, total_a_pagar=43330.06)
    res, _ = procesar(datos, None, date(2022, 12, 1))
    assert len(res.cuotas) == 2


def test_foto_cabeza_abajo_se_da_vuelta_y_se_lee_una_vez_mas(monkeypatch):
    """Una foto cabeza abajo se gira y se lee de nuevo; nunca más de dos lecturas."""
    import io as _io
    import json as _json
    from types import SimpleNamespace

    from PIL import Image

    from app.routers.whatsapp import extraccion_documento as ed
    from app.services import uso_ia_service

    base = {
        "cabeza_abajo": True, "legible": True, "documento_tipo": "ticket_compra", "pais": "AR",
        "total_visible": True, "movimientos": [
            {"monto": 1986, "moneda": "ARS", "descripcion": "Kiosco", "sentido": "egreso", "fecha": None}
        ], "cuotas": [],
    }
    mandadas = []

    def crear(**kwargs):
        mandadas.append(kwargs["messages"][1]["content"][0]["image_url"]["url"])
        datos = _json.dumps(base)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=datos))])

    cliente = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=crear)))
    monkeypatch.setattr(ed, "get_openai_client", lambda: cliente)
    monkeypatch.setattr(uso_ia_service, "registrar_uso_ia", lambda **k: None)
    img = Image.new("RGB", (40, 80), "white")
    img.paste("black", (0, 0, 40, 20))
    salida = _io.BytesIO()
    img.save(salida, format="PNG")

    res, err = ed.extraer_movimientos_de_imagen(salida.getvalue(), "image/png")
    assert err is None and res.movimientos[0].monto == Decimal("1986")
    assert len(mandadas) == 2 and mandadas[0] != mandadas[1]
    base["cabeza_abajo"] = False
    mandadas.clear()
    ed.extraer_movimientos_de_imagen(salida.getvalue(), "image/png")
    assert len(mandadas) == 1


@pytest.mark.parametrize(
    "estado, motivo",
    [
        ("Aprobada", None), ("Exitosa", None), ("Acreditado", None), ("Transferencia realizada", None),
        ("Autorizado", None), ("", None), (None, None),
        ("Rechazada", "no_aprobado"), ("Pendiente", "no_aprobado"), ("No aprobada", "no_aprobado"),
        ("No acreditada", "no_aprobado"), ("En proceso", "no_aprobado"), ("Pago devuelto", "no_aprobado"),
        ("Algo que no conocemos", "no_aprobado"),
    ],
)
def test_estado_de_la_operacion(estado, motivo):
    """Una transferencia exitosa se anota; una pendiente, rechazada o que no se entiende, no."""
    from app.routers.whatsapp.extraccion_documento import motivo_omision

    assert motivo_omision("Juan", "Transferencia", None, estado) == motivo


def test_manda_la_moneda_escrita_y_la_inicial_del_medio_no_es_el_usuario():
    """La moneda escrita le gana al país; "$" a secas y euros siguen el país. "Juan P Gomez" no es Juan Perez."""
    from app.routers.whatsapp.extraccion_documento import nombre_es_usuario, resolver_moneda_por_pais

    for moneda, pais, escrito, esperado in (
        ("ARS", "US", "Total: ARS$ 8.499,00", "ARS"),
        ("ARS", "CL", "185.400 pesos argentinos", "ARS"),
        ("USD", "NL", "US$ 320,00", "USD"),
        ("USD", "ES", "Total 50 €", "OTRA"),
        ("ARS", "US", "$ 20.00", "USD"),
        ("ARS", "MX", "$ 200.00", "OTRA"),
    ):
        assert resolver_moneda_por_pais(moneda, pais, escrito) == esperado, (moneda, pais, escrito)
    assert nombre_es_usuario("Juan P Gomez", "Juan Perez") is False
    assert nombre_es_usuario("Juan Carlos P", "Juan Perez") is True


def _hoja(*renglones):
    """Una página simulada: cada renglón es (alto, [(texto, borde derecho), ...])."""
    palabras = [
        {"text": t, "x0": x - 5, "x1": x, "top": top} for top, fila in renglones for t, x in fila
    ]
    lineas = [
        {"text": " ".join(t for t, _ in fila), "x1": fila[-1][1], "top": top} for top, fila in renglones
    ]
    return SimpleNamespace(
        extract_text=lambda: "\n".join(ln["text"] for ln in lineas),
        extract_words=lambda: palabras,
        extract_text_lines=lambda return_chars=False: lineas,
    )


def _leer_hojas(*hojas):
    from app.services.importacion.utils import leer_texto_y_columnas

    texto, conocidas = leer_texto_y_columnas(SimpleNamespace(pages=list(hojas)))
    return [ln for ln in texto.split("\n") if ln[:2].isdigit()], conocidas


_TITULO = (50, [("FECHA", 40), ("DETALLE", 120), ("PESOS", 400), ("DOLARES", 500)])
_COTO = (70, [("10/12/26", 40), ("COTO", 90), ("1.500,00", 400)])
_NETFLIX = (80, [("11/12/26", 40), ("NETFLIX", 90), ("19,00", 500)])
_MARCADOS = ["10/12/26 COTO 1.500,00", "11/12/26 NETFLIX 19,00 USD"]


def test_moneda_por_el_titulo_que_corresponde():
    """El cuadro de saldos no define las columnas, esté corrido o justo sobre la de pesos."""
    for pesos, dolares in ((200, 300), (300, 400)):
        cuadro = [
            (10, [("CONCEPTO", 60), ("PESOS", pesos), ("DOLARES", dolares)]),
            (20, [("SALDO", 60), ("900.000,00", pesos), ("120,00", dolares)]),
        ]
        assert _leer_hojas(_hoja(*cuadro, _TITULO, _COTO, _NETFLIX)) == (_MARCADOS, True)
    # Título en dos renglones, y con ARS / USD
    partido = [(50, _TITULO[1][2:]), (60, _TITULO[1][:2])]
    assert _leer_hojas(_hoja(*partido, _COTO, _NETFLIX)) == (_MARCADOS, True)
    otro = (50, [("DIA", 40), ("COMERCIO", 120), ("ARS", 400), ("USD", 500)])
    assert _leer_hojas(_hoja(otro, _COTO, _NETFLIX)) == (_MARCADOS, True)
    # La segunda hoja sigue con el título de la primera
    assert _leer_hojas(_hoja(_TITULO, _COTO), _hoja(_NETFLIX)) == (_MARCADOS, True)


def test_moneda_que_no_se_sabe_no_se_afirma():
    """Sin columnas claras no se marca nada y no se dice que lo demás está en pesos."""
    sueltos = [m.removesuffix(" USD") for m in _MARCADOS]
    assert _leer_hojas(_hoja(_COTO, _NETFLIX)) == (sueltos, False)
    # Un cuadro en la segunda hoja que contradice al título: el renglón queda sin moneda
    cuadro = [
        (10, [("DETALLE", 60), ("PESOS", 300), ("DOLARES", 400)]),
        (20, [("SALDO", 60), ("900.000,00", 300), ("120,00", 400)]),
    ]
    assert _leer_hojas(_hoja(_TITULO, _NETFLIX), _hoja(*cuadro, _COTO)) == (_MARCADOS[::-1], False)
    # "CONSUMOS EN PESOS" corta el cuadro de arriba
    seccion = (50, [("CONSUMOS", 60), ("EN", 70), ("PESOS", 100)])
    assert _leer_hojas(_hoja(*cuadro, seccion, _COTO)) == ([sueltos[0]], False)


def test_moneda_con_importe_en_las_dos_columnas():
    """Con "0,00" en una columna vale la otra; un renglón que ya dice su moneda no se toca."""
    renglones, conocidas = _leer_hojas(_hoja(
        _TITULO,
        (70, [("10/12/26", 40), ("COTO", 90), ("1.500,00", 400), ("0,00", 500)]),
        (80, [("11/12/26", 40), ("NETFLIX", 90), ("0,00", 400), ("19,00", 500)]),
        (90, [("12/12/26", 40), ("STEAM", 90), ("U$S", 470), ("9,00", 500)]),
    ))
    assert conocidas
    assert [r.endswith(" USD") for r in renglones] == [False, True, False]


def test_titulares_en_resumen_partido():
    """Cada parte dice de quién son sus consumos, con el título arriba o con el total abajo."""
    from app.services.importacion.utils import anotar_titulares, titulares_por_renglon

    arriba = "Consumos de ANA PRUEBA\n01/10/26 A 1,00\nTotal consumos de ANA PRUEBA 1,00\n" \
             "Consumos de BRUNO EJEMPLO\n02/10/26 B 2,00\n03/10/26 C 3,00"
    ana, bruno = "ANA PRUEBA", "BRUNO EJEMPLO"
    assert titulares_por_renglon(arriba) == [ana, ana, ana, bruno, bruno, bruno]
    abajo = "ANA PRUEBA\n01-Oct-26 A 1,00\nTOTAL TITULAR ANA PRUEBA 1.093,86 30,00\n" \
            "02-Oct-26 B 2,00\n03-Oct-26 C 3,00\nTOTAL ADICIONAL BRUNO EJEMPLO 5,00\nIMPUESTO 1,00"
    assert titulares_por_renglon(abajo) == [ana, ana, ana, bruno, bruno, bruno, None]
    lineas, duenos = abajo.split("\n"), titulares_por_renglon(abajo)
    assert anotar_titulares(lineas[4:5], duenos[4:5]) == "Consumos de BRUNO EJEMPLO\n03-Oct-26 C 3,00"
    assert anotar_titulares(lineas[1:4], duenos[1:4]).split("\n")[3] == "Consumos de BRUNO EJEMPLO"
    visa = "Tarjeta 4100 Total Consumos de ANA PRUEBA 2.588,56 179,70"
    asterisco = "TARJETA 4101 TOTAL CONSUMOS DE BRUNO EJEMPLO 1.340.462,31 * 124,62 *"
    assert titulares_por_renglon(f"01/10/26 A 1,00\n{visa}\n02/10/26 B 2,00\n{asterisco}") == [ana, ana, bruno, bruno]
    assert titulares_por_renglon("Tarjeta terminada en 4100 - ANA PRUEBA\n01/10/26 A 1,00") == [ana, ana]
    assert titulares_por_renglon("Tarjeta 4100 - Visa Gold\n01/10/26 A 1,00") == [None, None]
    nadie = "Consumos del mes en pesos\n01/10/26 A 1,00\nTotal consumos en el exterior 1,00\nTOTAL EN PESOS 2,00"
    assert titulares_por_renglon(nadie) == [None] * 4
    assert anotar_titulares(nadie.split("\n"), [None] * 4) == nadie
