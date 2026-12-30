# -*- coding: utf-8 -*-
"""Casos de la revisión de S5: qué no es la respuesta a "¿Ya cobraste?"."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.respuesta_cobro import RespuestaCobro
from app.models.transaccion import TipoTransaccion, Transaccion
from app.routers.whatsapp import extraccion_documento as extraccion
from app.routers.whatsapp.cobros_texto_wpp import leer_cobro, leer_monto_suelto
from app.routers.whatsapp.cobros_vocab_wpp import leer_forma
from app.routers.whatsapp_ia import _procesar_mensaje_whatsapp_background
from tests.test_cobros_wpp import (
    NADA,
    TEL,
    _entorno_seguro,
    _enviar,
    _feriados_fijos,
    _ia,
    _preparar_sueldo_esperado,
    bot_fixture,
    db_fixture,
)

_ = (_entorno_seguro, _feriados_fijos, bot_fixture, db_fixture)
HOY = date(2026, 12, 8)
GASTO = {
    "intent": "registrar_transaccion", "confianza": 0.98, "slot_filling": False,
    "respuesta_usuario": "",
    "entidades": {"tipo": "egreso", "monto": 5000, "moneda": "ARS",
                  "categoria": "Alimentación > Kiosco", "descripcion": "Kiosco",
                  "billetera_origen": "Santander"},
}


def _pie(db, bot, monkeypatch):
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=HOY)
    _ia(monkeypatch, GASTO)
    _enviar(TEL, "gasté 5000 en el kiosco con Santander")
    assert "¿Ya cobraste?" in bot["enviados"][-1]
    _ia(monkeypatch, NADA)


def _foto(monkeypatch):
    lectura = extraccion.ResultadoExtraccion(
        documento_tipo="captura_actividad", billetera_texto="Santander", total_vistos=1,
        movimientos=[extraccion.MovimientoExtraido(
            fecha=HOY, monto=Decimal("15000"), moneda="ARS", descripcion="Edenor",
            categoria="Vivienda > Electricidad", sentido="egreso")],
        rendimientos=[], omitidos=[], vencimiento=None, cuotas=[])
    entrada = "app.routers.whatsapp.etapa_entrada."
    monkeypatch.setattr(entrada + "_descargar_medio_meta", lambda _m: (b"f", "image/jpeg"))
    monkeypatch.setattr(entrada + "extraer_movimientos_de_imagen", lambda **_k: (lectura, None))
    _procesar_mensaje_whatsapp_background({
        "msg": {"id": uuid4().hex, "from": TEL, "type": "image",
                "image": {"id": "i", "mime_type": "image/jpeg", "caption": ""}},
        "wamid": uuid4().hex, "from_number": TEL, "msg_type": "image", "t_inicio": 0.0})


def _respondida(db) -> list:
    db.expire_all()
    return [r.respuesta for r in db.scalars(select(RespuestaCobro)) if r.respuesta]


def _montos(db, tipo) -> list:
    db.expire_all()
    return [int(t.monto) for t in db.scalars(select(Transaccion).where(Transaccion.tipo == tipo))]


def test_si_despues_de_una_foto_anota_la_foto(db, bot, monkeypatch):
    _pie(db, bot, monkeypatch)
    _foto(monkeypatch)
    assert bot["enviados"][-1].startswith("¿Anoto $15.000")
    _enviar(TEL, "sí")
    assert bot["enviados"][-1].startswith("Listo, anoté $15.000")
    assert 15000 in _montos(db, TipoTransaccion.EGRESO)
    assert _respondida(db) == []


@pytest.mark.parametrize("dicho", ["no", "todavía no"])
def test_no_despues_de_una_foto_no_contesta_el_sueldo(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _foto(monkeypatch)
    _enviar(TEL, dicho)
    assert _respondida(db) == []
    assert 15000 not in _montos(db, TipoTransaccion.EGRESO)


@pytest.mark.parametrize("dicho", [
    "300 mil de alquiler", "300 mil el alquiler", "alquiler 300 mil", "20 mil del plan",
    "plan 20 mil", "el 10", "el 5", "si, el 10",
])
def test_no_es_la_respuesta_a_ya_cobraste(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    antes = _montos(db, TipoTransaccion.INGRESO)
    _enviar(TEL, dicho)
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    assert "si" not in _respondida(db)


@pytest.mark.parametrize("dicho", [
    "300 mil de aguinaldo", "aguinaldo 300 mil", "300 mil de jubilación", "300 mil de la beca",
])
def test_otro_cobro_no_da_por_cobrado_el_sueldo(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, dicho)
    assert "si" not in _respondida(db)


@pytest.mark.parametrize("dicho", ["el 5", "2", "1"])
def test_un_dia_no_es_un_monto(db, bot, monkeypatch, dicho):
    assert leer_monto_suelto(dicho, HOY) is None
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "sí")
    antes = _montos(db, TipoTransaccion.INGRESO)
    _enviar(TEL, dicho)
    assert _montos(db, TipoTransaccion.INGRESO) == antes


@pytest.mark.parametrize("dicho", [
    "¿mi mes arranca cuando cobro?", "mi mes arranca el 15?", "¿mi mes arranca el 1?",
])
def test_una_pregunta_no_cambia_el_mes(dicho):
    assert leer_cobro(dicho, HOY) is None


def test_usd_es_dolares():
    assert leer_forma("cobro 1000 usd el 5").moneda == "USD"


@pytest.mark.parametrize("dicho", ["900 mil", "850.000", "si, 1 palo ayer en galicia"])
def test_lo_que_ya_andaba_sigue(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, dicho)
    assert "si" in _respondida(db)
