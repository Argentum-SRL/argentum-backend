"""
7.14 D4 — Lectura de tickets con renglones (extraccion_renglones.py):
- ticket_desde_respuesta con dicts (no es ticket, crédito conservado, factura servicio,
  datos rotos, miles de 3 decimales y peso 0.350, moneda por país).
- esquema_ticket estricto sin mutar ESQUEMA_EXTRACCION.
- leer_ticket con cliente OpenAI falso (foto, foto cabeza abajo, PDF con texto, PDF sin texto).
"""
from __future__ import annotations

import copy
from datetime import date
from decimal import Decimal
import io
import json
from types import SimpleNamespace

from PIL import Image

from app.routers.whatsapp import extraccion_documento, extraccion_renglones
from app.routers.whatsapp.extraccion_documento import ESQUEMA_EXTRACCION
from app.routers.whatsapp.extraccion_renglones import (
    esquema_ticket,
    leer_ticket,
    ticket_desde_respuesta,
)
from app.services import uso_ia_service
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 22)


def _mov_base(**campos) -> dict:
    base = {
        "fecha": "2026-12-20",
        "monto": 21000,
        "moneda": "ARS",
        "descripcion": "La Farola",
        "sentido": "egreso",
        "categoria": "Alimentación",
        "tipo_operacion": "Compra",
        "medio_pago": "Visa débito",
        "estado": "Aprobado",
        "contraparte_es_usuario": False,
    }
    base.update(campos)
    return base


def _data_base(**campos) -> dict:
    base = {
        "cabeza_abajo": False,
        "legible": True,
        "documento_tipo": "ticket_compra",
        "pais": "AR",
        "moneda_escrita": "$",
        "total_visible": True,
        "total_a_pagar": None,
        "saldo_anterior": None,
        "cargos_periodo": None,
        "transferencia": None,
        "billetera_texto": None,
        "vencimiento": None,
        "vencimiento_impreso": None,
        "movimientos": [_mov_base()],
        "cuotas": [],
        "propina_sugerida": None,
        "renglones": [
            {
                "descripcion": "Pizza",
                "cantidad": 1,
                "precio_unitario": 12000,
                "importe": 12000,
                "tipo": "consumo",
                "descuento_de": None,
                "de_banco": False,
            },
            {
                "descripcion": "Cerveza",
                "cantidad": 3,
                "precio_unitario": 3000,
                "importe": 9000,
                "tipo": "consumo",
                "descuento_de": None,
                "de_banco": False,
            },
        ],
    }
    base.update(campos)
    return base


def _jpeg_chico() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), (255, 255, 255)).save(buf, format="JPEG")
    return buf.getvalue()


def _respuesta_falsa(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
    )


def _verificar_estricto(nodo: dict) -> None:
    """Recorre todos los objetos del JSON Schema verificando strict/required/additionalProperties."""
    if not isinstance(nodo, dict):
        return
    if "properties" in nodo:
        assert nodo.get("additionalProperties") is False
        assert set(nodo["properties"].keys()) == set(nodo.get("required", []))
        for sub in nodo["properties"].values():
            _verificar_estricto(sub)
    if "items" in nodo:
        _verificar_estricto(nodo["items"])


def test_esquema_ticket_estricto_y_no_muta_whatsapp():
    """esquema_ticket es estricto en cada objeto y ESQUEMA_EXTRACCION queda intacto."""
    antes = copy.deepcopy(ESQUEMA_EXTRACCION)
    esq = esquema_ticket(["Alimentación", "Transporte"])

    assert ESQUEMA_EXTRACCION == antes
    assert esq["json_schema"]["name"] == "ticket_grupo"
    assert esq["json_schema"]["strict"] is True
    schema = esq["json_schema"]["schema"]
    assert "propina_sugerida" in schema["properties"]
    assert "renglones" in schema["properties"]
    assert "propina_sugerida" not in ESQUEMA_EXTRACCION["json_schema"]["schema"]["properties"]
    assert "renglones" not in ESQUEMA_EXTRACCION["json_schema"]["schema"]["properties"]
    _verificar_estricto(schema)


def test_ticket_desde_respuesta_no_es_e_ilegible():
    """Resumen de tarjeta, préstamo, captura múltiple e ilegible devuelven el código esperado."""
    for doc in ("resumen_tarjeta", "prestamo"):
        t, err = ticket_desde_respuesta(_data_base(documento_tipo=doc), [], HOY)
        assert (t, err) == (None, "NO_ES")

    t_ileg, err_ileg = ticket_desde_respuesta(_data_base(legible=False), [], HOY)
    assert (t_ileg, err_ileg) == (None, "ILEGIBLE")

    t_cap2, err_cap2 = ticket_desde_respuesta(
        _data_base(documento_tipo="captura_actividad", movimientos=[_mov_base(), _mov_base()]),
        [],
        HOY,
    )
    assert (t_cap2, err_cap2) == (None, "NO_ES")

    t_cap1, err_cap1 = ticket_desde_respuesta(
        _data_base(documento_tipo="captura_actividad", movimientos=[_mov_base()]),
        ["Alimentación"],
        HOY,
    )
    assert err_cap1 is None
    assert t_cap1 is not None
    assert t_cap1.renglones == ()
    assert t_cap1.total == Decimal("21000")


def test_ticket_desde_respuesta_credito_no_se_descarta():
    """Un pago con tarjeta de crédito se conserva completo en grupos."""
    data = _data_base(movimientos=[_mov_base(medio_pago="Mastercard crédito", monto=18500)])
    t, err = ticket_desde_respuesta(data, ["Alimentación"], HOY)

    assert err is None
    assert t is not None
    assert t.total == Decimal("18500")
    assert t.medio_pago == "Mastercard crédito"


def test_ticket_desde_respuesta_factura_servicio():
    """Factura de servicio resta deuda anterior y no lleva renglones."""
    data = _data_base(
        documento_tipo="factura_servicio",
        total_a_pagar=15000,
        saldo_anterior=4000,
        cargos_periodo=11000,
        movimientos=[_mov_base(descripcion="EPE", monto=15000)],
    )
    t, err = ticket_desde_respuesta(data, ["Servicios"], HOY)

    assert err is None
    assert t is not None
    assert t.total == Decimal("11000")
    assert t.renglones == ()


def test_ticket_desde_respuesta_miles_tres_decimales_y_peso():
    """1.500 con tres decimales pasa a 1500 en importes, pero cantidad 0.350 queda 0.350."""
    data = _data_base(
        movimientos=[_mov_base(monto=Decimal("1.500"))],
        renglones=[
            {
                "descripcion": "Queso",
                "cantidad": Decimal("0.350"),
                "precio_unitario": "4.285",
                "importe": Decimal("1.500"),
                "tipo": "consumo",
                "descuento_de": None,
                "de_banco": False,
            },
            {
                "descripcion": "Pan",
                "cantidad": "0.350",
                "precio_unitario": 1.662,
                "importe": "1.500",
                "tipo": "consumo",
                "descuento_de": None,
                "de_banco": False,
            },
        ],
    )
    t, err = ticket_desde_respuesta(data, ["Alimentación"], HOY)

    assert err is None
    assert t is not None
    assert t.total == Decimal("1500")
    assert t.renglones[0].cantidad == Decimal("0.350")
    assert t.renglones[0].precio_unitario == Decimal("4285")
    assert t.renglones[0].importe == Decimal("1500")
    assert t.renglones[1].cantidad == Decimal("0.350")
    assert t.renglones[1].precio_unitario == Decimal("1662")
    assert t.renglones[1].importe == Decimal("1500")


def test_ticket_desde_respuesta_moneda_por_pais_y_fecha_futura():
    """Resuelve moneda según país/escrito ('OTRA' → None) y descarta fecha futura."""
    t_br, err_br = ticket_desde_respuesta(
        _data_base(
            pais="BR",
            moneda_escrita="R$",
            movimientos=[_mov_base(moneda="ARS", fecha="2026-12-23")],
        ),
        ["Alimentación"],
        HOY,
    )
    assert err_br is None
    assert t_br is not None
    assert t_br.moneda is None
    assert t_br.moneda_escrita == "R$"
    assert t_br.fecha is None

    t_us, err_us = ticket_desde_respuesta(
        _data_base(
            pais="US",
            moneda_escrita="$",
            movimientos=[_mov_base(moneda="ARS")],
        ),
        ["Alimentación"],
        HOY,
    )
    assert err_us is None
    assert t_us is not None
    assert t_us.moneda == "USD"


def test_ticket_desde_respuesta_datos_rotos_no_explota():
    """Tipos raros, nulls o valores inválidos en renglones no rompen el parseo."""
    data = _data_base(
        movimientos=[_mov_base(categoria="Inventada", descripcion="  Bar   Central  ")],
        renglones=[
            "no es un dict",
            {
                "descripcion": "   " + "A" * 150,
                "cantidad": True,
                "precio_unitario": "xxx",
                "importe": float("nan"),
                "tipo": "desconocido",
                "descuento_de": "no",
                "de_banco": "si",
            },
        ],
    )
    t, err = ticket_desde_respuesta(data, ["Alimentación"], HOY)

    assert err is None
    assert t is not None
    assert t.categoria is None
    assert t.comercio == "Bar Central"
    assert len(t.renglones) == 1
    r = t.renglones[0]
    assert len(r.descripcion) == 120
    assert r.cantidad is None
    assert r.precio_unitario is None
    assert r.importe is None
    assert r.tipo == "consumo"
    assert r.descuento_de is None
    assert r.de_banco is False


def test_leer_ticket_foto_cabeza_abajo_y_pdfs(monkeypatch):
    """leer_ticket con cliente falso cubre foto, foto cabeza abajo (2 llamadas), PDF texto y PDF escaneado."""
    fijar_hoy(monkeypatch, HOY)
    llamadas_uso: list[str] = []
    monkeypatch.setattr(
        uso_ia_service,
        "registrar_uso_ia",
        lambda **kw: llamadas_uso.append(kw["funcion"]),
    )

    respuestas: list[dict] = []
    pedidos: list[dict] = []

    class _FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        def _create(self, **kwargs):
            pedidos.append(kwargs)
            return _respuesta_falsa(respuestas.pop(0))

    monkeypatch.setattr(extraccion_documento, "get_openai_client", lambda: _FakeClient())

    # 1. Foto normal
    respuestas.append(_data_base())
    t1, err1 = leer_ticket(_jpeg_chico(), "image/jpeg", ["Alimentación"], usuario_id=None)
    assert err1 is None and t1 is not None
    assert t1.en_texto is None
    assert len(t1.renglones) == 2
    assert len(pedidos) == 1
    assert pedidos[0]["response_format"]["json_schema"]["name"] == "ticket_grupo"

    # 2. Foto cabeza abajo: se lee dos veces
    pedidos.clear()
    respuestas.extend([_data_base(cabeza_abajo=True), _data_base(cabeza_abajo=False)])
    t2, err2 = leer_ticket(_jpeg_chico(), "image/jpeg", ["Alimentación"], usuario_id=None)
    assert err2 is None and t2 is not None
    assert len(pedidos) == 2

    # 3. PDF con texto: usa consultar_texto_pdf y llena en_texto
    pedidos.clear()
    texto_pdf = "La Farola\nPizza $ 12.000,00\nCerveza $ 9.000,00\nTotal $ 21.000,00\n" + "x" * 100
    monkeypatch.setattr(
        extraccion_renglones, "leer_texto_pdf", lambda _b, max_paginas=6: (texto_pdf, None)
    )
    respuestas.append(_data_base())
    t3, err3 = leer_ticket(b"%PDF-1.4 contenido", "application/pdf", ["Alimentación"], usuario_id=None)
    assert err3 is None and t3 is not None
    assert t3.en_texto is not None
    assert Decimal("12000.00") in t3.en_texto
    assert len(pedidos) == 1
    assert isinstance(pedidos[0]["messages"][1]["content"], str)

    # 4. PDF sin texto (escaneado): renderiza páginas y llama a consultar_imagen
    pedidos.clear()
    monkeypatch.setattr(
        extraccion_renglones, "leer_texto_pdf", lambda _b, max_paginas=6: (None, "SIN_TEXTO")
    )
    monkeypatch.setattr(
        extraccion_renglones,
        "paginas_pdf_a_imagenes",
        lambda _b, max_paginas=3: [_jpeg_chico(), _jpeg_chico()],
    )
    respuestas.append(_data_base())
    t4, err4 = leer_ticket(b"%PDF-1.4 escaneado", "application/pdf", ["Alimentación"], usuario_id=None)
    assert err4 is None and t4 is not None
    assert t4.en_texto is None
    assert len(pedidos) == 1
    partes_img = [p for p in pedidos[0]["messages"][1]["content"] if p["type"] == "image_url"]
    assert len(partes_img) == 2
    # Un ticket largo espera más que un comprobante; WhatsApp sigue con lo del cliente.
    assert pedidos[0]["timeout"] == 45.0
    pedidos.clear()
    respuestas.append(_data_base())
    extraccion_documento.extraer_movimientos_de_imagen(_jpeg_chico(), "image/jpeg")
    assert "timeout" not in pedidos[0]
    llamadas_uso.remove("imagen_whatsapp")

    # Todas las llamadas registraron uso bajo la función 'ticket_grupo'
    assert llamadas_uso and all(f == "ticket_grupo" for f in llamadas_uso)
