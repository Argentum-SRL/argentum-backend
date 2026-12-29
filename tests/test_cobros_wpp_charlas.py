# -*- coding: utf-8 -*-
"""S5: conversaciones enteras de cobros por WhatsApp, con lo que contesta el bot y lo que anota."""
from __future__ import annotations

from datetime import date
import re

import pytest

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.services import ai_service
from app.models.transaccion import Transaccion
from tests.test_cobros_wpp import (
    _entorno_seguro,
    _feriados_fijos,
    _preparar_sueldo_esperado,
    bot_fixture,
    db_fixture,
)
from tests.test_vc4a_wpp_cuentas import TEL, _enviar

_ = (_entorno_seguro, _feriados_fijos, bot_fixture, db_fixture)

GASTO = "gasté 5000 en el kiosco con santander"
PIE = "¿Ya cobraste? Si querés, contame: _cobré 850 mil ayer_."
ANOTE_GASTO = "Listo, anoté $5.000 en Kiosco desde Santander."


def _ia_simple(*args, **kwargs) -> dict:
    """IA de mentira: 'gasté N' es un gasto, 'cobré N' un ingreso; lo demás no lo entiende."""
    texto = next((x for x in [*args, *kwargs.values()] if isinstance(x, str)), "").lower()
    numero = re.search(r"\d+(?:\.\d+)*", texto)
    respuesta = {"intent": "registrar_transaccion", "confianza": 0.98, "slot_filling": False,
                 "respuesta_usuario": ""}
    if numero and texto.startswith(("gast", "cobr")):
        monto = float(numero.group(0).replace(".", "")) * (1000 if " mil" in texto else 1)
        es_gasto = texto.startswith("gast")
        entidades = {
            "tipo": "egreso" if es_gasto else "ingreso",
            "monto": monto,
            "moneda": "ARS",
            "categoria": "Alimentación > Kiosco" if es_gasto else "Trabajo > Sueldo",
            "descripcion": "Kiosco" if es_gasto else "Sueldo",
        }
        if "santander" in texto:
            entidades["billetera_origen"] = "Santander"
        return {**respuesta, "entidades": entidades}
    return {"intent": "desconocido", "entidades": {}, "confianza": 1.0,
            "respuesta_usuario": "No te entendí."}


# (con un sueldo que ya tendría que haber entrado, [(mensaje, respuesta exacta o su comienzo...)], movimientos)
CHARLAS: dict[str, tuple[bool, list[tuple[str, str]], int]] = {
    "la cuenta que dijo se respeta": (False, [
        ("cobré", "¿Cuánto cobraste?"),
        ("850 lucas en mp", "Listo, anoté un ingreso de $850"),
    ], 1),
    "dice con cual arranca por orden": (False, [
        ("tengo dos trabajos, uno los viernes y el otro el 5",
         "¿Con cuál arranca tu mes?\n1. El segundo\n2. Siempre el mismo día"),
        ("el primero", "Con ese no se puede. Elegí del 1 al 2."),
        ("el segundo", "Listo, guardé tus dos cobros.\nTu mes arranca cuando cobrás."),
    ], 0),
    "cobro en dolares aparte del de pesos": (False, [
        ("cobro el sueldo el 10", "¿Cobrás el 10 de cada mes?"),
        ("dale", "Listo, guardé que cobrás el 10 de cada mes."),
        ("cobro en dólares el 5", "¿Cobrás el 5 de cada mes en dólares?"),
        ("sí", "Listo, guardé que cobrás el 5 de cada mes."),
        ("cuando cobro", "Cobrás así:\n- "),
    ], 0),
    "cobro nuevo con nombre se suma": (False, [
        ("cobro del 1 al 10", "¿Cobrás entre el 1 y el 10?"),
        ("si", "Listo, guardé que cobrás entre el 1 y el 10."),
        ("cuando cobro", "Cobrás entre el 1 y el 10."),
        ("cobro la jubi el 10", "Lo sumo como otro cobro: Jubilación.\n¿Cobrás el 10 de cada mes?"),
        ("si", "Listo, guardé que cobrás el 10 de cada mes."),
        ("ya no cobro la jubi", "¿Ya no cobrás esto: Jubilación, el 10 de cada mes?"),
        ("si", "Listo, ya no lo espero."),
        ("cuando cobro", "Cobrás entre el 1 y el 10."),
    ], 0),
    "un mensaje de otra cosa no se pierde": (False, [
        ("cobro el 5", "¿Cobrás el 5 de cada mes?"),
        (GASTO, ANOTE_GASTO),
        ("tengo dos trabajos", "Contame cómo cobrás el primero, así: _cobro del 1 al 10_."),
        ("gasté 7000 en el kiosco con santander", "Listo, anoté $7.000 en Kiosco desde Santander."),
    ], 2),
    "precio de un trabajo": (False, [
        ("cobro 500 por el corte", "¿Anoto que cobraste $500?"),
        ("si", "Listo, anoté un ingreso de $500"),
    ], 1),
    "un vale que no era adelanto": (False, [
        ("me dieron un vale de 20 mil", "¿Es un adelanto de sueldo de $20.000?"),
        ("no", "Listo, anoté un ingreso de $20.000"),
    ], 1),
    "contesta que si al pie": (True, [
        (GASTO, f"{ANOTE_GASTO}\n{PIE}"),
        ("si", "¿Cuánto cobraste?"),
        ("900 mil ayer", "Listo, anoté un ingreso de $900.000 en Galicia · Pesos (Sueldo, ayer)."),
        ("gasté 6000 en el kiosco con santander", "Listo, anoté $6.000 en Kiosco desde Santander."),
    ], 3),
    "contesta el monto al pie, en otra cuenta": (True, [
        (GASTO, f"{ANOTE_GASTO}\n{PIE}"),
        ("850 mil en mp", "Listo, anoté un ingreso de $850.000 en Mercado Pago · Disponible (Sueldo)."),
    ], 2),
    "un gasto despues del pie no es un cobro": (True, [
        (GASTO, f"{ANOTE_GASTO}\n{PIE}"),
        ("3000 en el chino", "No te entendí."),
    ], 1),
    "un numero suelto despues del pie no es un cobro": (True, [
        (GASTO, f"{ANOTE_GASTO}\n{PIE}"),
        ("2", "Mandaste solo un número."),
    ], 1),
    "la mitad y despues el resto": (True, [
        ("me pagaron la mitad, 500 mil", "Listo, anoté un ingreso de $500.000 en Galicia · Pesos (Sueldo)."),
        ("cuando cobro", "Del cobro del 5/12 todavía falta una parte.\n"
                         "Cuando te la paguen, contame, así: _cobré 400 mil ayer_."),
        ("me pagaron la otra mitad", "¿Cuánto te pagaron?"),
        ("400 mil", "Listo, anoté un ingreso de $400.000 en Galicia · Pesos (Sueldo)."),
        ("cuando cobro", "Tu próximo cobro es el 5/1, en 28 días."),
    ], 2),
}


@pytest.mark.parametrize("nombre", list(CHARLAS))
def test_charla(db, bot, monkeypatch, nombre):
    """Cada mensaje tiene una sola respuesta, bien escrita, y se anota solo lo que corresponde."""
    con_sueldo, pasos, movimientos = CHARLAS[nombre]
    if con_sueldo:
        _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))
    monkeypatch.setattr(ai_service, "procesar_mensaje", _ia_simple)
    antes = db.query(Transaccion).count()
    for mensaje, esperado in pasos:
        n = len(bot["enviados"])
        _enviar(TEL, mensaje)
        nuevos = bot["enviados"][n:]
        assert len(nuevos) == 1, (mensaje, nuevos)
        assert problemas_texto_wpp(nuevos[0]) == [], nuevos[0]
        if esperado.endswith((".", "?", "día")):
            assert nuevos[0] == esperado or (
                esperado.startswith(("No te entendí", "Mandaste")) and nuevos[0].startswith(esperado)
            ), (mensaje, nuevos[0])
        else:
            assert nuevos[0].startswith(esperado), (mensaje, nuevos[0])
    db.expire_all()
    assert db.query(Transaccion).count() - antes == movimientos
