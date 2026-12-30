# -*- coding: utf-8 -*-
"""
Con qué se pagó, en palabras de la persona (28/12/2026): qué es y qué no es una tarjeta de crédito en
una lista de gastos, qué se puede contestar a "¿Con qué tarjeta fue?" y cómo se corrige la propuesta.
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.tarjeta_credito import RedTarjeta
from app.models.transaccion import Transaccion
from app.routers.whatsapp.cuotas_texto_wpp import cuotas_dichas
from app.routers.whatsapp.lote_tarjeta_wpp import tarjetas_nombradas
from app.utils.texto import normalizar_texto
from tests.test_fallas_bot_m2d import _entorno_seguro, db_fixture  # noqa: F401
from tests.test_wpp_compra_tarjeta import (  # noqa: F401
    AMEX, HOY, MENU_VISAS, SUPER, VISA_GAL, VISA_SAN, _compras, _dos, _ia, decir_fixture,
)


def _tarjeta(nombre: str, red: RedTarjeta, banco: str) -> SimpleNamespace:
    billetera = SimpleNamespace(nombre=banco, apodo=None, subtipo=None, contenedor=None, contenedor_id=None,
                                billetera_contenedor=None)
    return SimpleNamespace(id=uuid4(), nombre=nombre, apodo=None, red=red, _alias_cache=None, billetera=billetera)


TARJETAS = [
    _tarjeta("Visa Galicia 1506", RedTarjeta.VISA, "Galicia"),
    _tarjeta("Amex Galicia 2745", RedTarjeta.AMEX, "Galicia"),
    _tarjeta("Visa Santander 5077", RedTarjeta.VISA, "Santander"),
]


# ---------------------------------------------------------------- qué es una tarjeta en una lista
@pytest.mark.parametrize(
    "mensaje",
    [
        "5000 en la tarjeta sube y 7000 en verdulería",
        "recargué la tarjeta sube 5000 y 7000 verdu",
        "cargué 5000 de credito al celu y 7000 en verdulería",
        "5000 de crédito para el celular y 7000 verdu",
        "5000 crédito claro y 7000 verdu",
        "se me acreditó el sueldo, gasté 5000 en super y 7000 en verdulería",
        "me acreditaron 9000 y gasté 7000",
        "pagué la cuota del crédito 5000 y 7000 en verdulería",
        "pagué 5000 del crédito personal y 7000 de verdu",
        "pagué 5000 del crédito hipotecario y 7000 verdu",
        "la cuota del crédito del auto 5000 y 7000 verdu",
        "compré una tarjeta de regalo de 5000 y 7000 verdu",
        "5000 en tarjetas de navidad y 7000 verdu",
        "tarjeta del subte 5000 y 7000 verdu",
        "plastificar la tarjeta 5000 y 7000 verdu",
        "5000 super y 7000 verdu con tarjeta prepaga",
        "5000 super y 7000 verdu con la tarjeta de mercado pago",
        "5000 super y 7000 verdu con la tarjeta ualá",
        "5000 super y 7000 verdu con la tarjeta de mi vieja",
        "5000 super y 7000 verdu con la tarjeta de juan",
        "5000 super y 7000 verdu, no usé la tarjeta",
        "5000 super y 7000 verdu sin tarjeta",
        "5000 super y 7000 verdu con visa debito",
        "5000 super y 7000 verdu con la tarjeta de debito",
        "5000 en la visa del pasaporte y 7000 verdu",
        "5000 flores con una tarjeta para el cumple y 7000 verdu",
        "5000 en tarjetas para el cumple y 7000 verdu",
        "5000 super y 7000 verdu con las tarjetas de mis viejos",
        "5000 super y 7000 verdu con la tarjeta alimentar",
        "5000 super y 7000 verdu con la tarjeta de débito que siempre uso",
        "5000 con crédito para el celu y 7000 verdu",
        "5000 en una visita al médico y 7000 verdu",
        "5000 jugo de naranja y 7000 verdu",
        "5000 super y 7000 verdu",
    ],
)
def test_lo_que_no_es_una_tarjeta_de_credito(mensaje):
    assert tarjetas_nombradas(mensaje, TARJETAS) == []


@pytest.mark.parametrize(
    "mensaje,cuales",
    [
        ("5000 super y 7000 verdu con la tarjeta", [0, 1, 2]),
        ("5000 super y 7000 verdu, tarjeta", [0, 1, 2]),
        ("tarjeta: 5000 super y 7000 verdu", [0, 1, 2]),
        ("5000 super y 7000 verdu a crédito", [0, 1, 2]),
        ("5000 super y 7000 verdu con la de crédito", [0, 1, 2]),
        ("pasé la tarjeta por 5000 super y 7000 verdu", [0, 1, 2]),
        ("5000 super y 7000 verdu con la tarjeta de siempre", [0, 1, 2]),
        ("5000 super y 7000 verdu con las tarjetas", [0, 1, 2]),
        ("5000 super y 7000 verdu con la tarjeta para el cumple", [0, 1, 2]),
        ("con la tarjeta para el cumple 5000 super y 7000 verdu", [0, 1, 2]),
        ("5000 super y 7000 verdu con la tarjeta que siempre uso", [0, 1, 2]),
        ("5000 super y 7000 verdu con la de crédito que siempre uso", [0, 1, 2]),
        ("5000 super y 7000 verdu a crédito para el cumple", [0, 1, 2]),
        ("5000 super y 7000 verdu, usé la tarjeta que siempre uso", [0, 1, 2]),
        ("5000 super y 7000 verdu con la tarjeta de la empresa", [0, 1, 2]),
        ("5000 super y 7000 verdu con la visa para el cumple", [0, 2]),
        ("5000 super y 7000 verdu con la visa que siempre uso", [0, 2]),
        ("5000 super y 7000 verdu con la visa del trabajo", [0, 2]),
        ("5000 super y 7000 verdu con la visa galicia para el cumple", [0]),
        ("5000 super y 7000 verdu con la visa", [0, 2]),
        ("5000 super y 7000 verdu con la tarjeta galicia", [0, 1]),
        ("5000 super y 7000 verdu con mi tarjeta visa galicia", [0]),
        ("5000 super y 7000 verdu con la amex", [1]),
        ("5000 super y 7000 verdu con la 1506", [0]),
        ("5000 tarjetas de navidad y 7000 verdu con la amex", [1]),
        ("cargué la tarjeta sube 5000 y 7000 verdu con la amex", [1]),
    ],
)
def test_lo_que_si_es_una_tarjeta(mensaje, cuales):
    assert {t.id for t in tarjetas_nombradas(mensaje, TARJETAS)} == {TARJETAS[i].id for i in cuales}


@pytest.mark.parametrize("mensaje", ["5000 en la tarjeta sube y 7000 en verdulería",
                                     "se me acreditó el sueldo, gasté 5000 en super y 7000 en verdulería",
                                     "cargué 5000 de credito al celu y 7000 en verdulería"])
def test_una_lista_sin_tarjeta_se_anota_sin_preguntar(db, decir, mensaje):
    assert decir(mensaje, _dos()).startswith("Listo, anoté 2 gastos desde Galicia")
    assert _compras(db) == [(5000, "Galicia", HOY), (7000, "Galicia", HOY)]


# ---------------------------------------------------------------- qué se contesta a "¿con qué tarjeta?"
CONTESTA = [
    ("2", VISA_SAN), ("con la santander", VISA_SAN), ("con la visa galicia", VISA_GAL), ("con la 5077", VISA_SAN),
    ("con la amex", AMEX),
    ("fue con débito", "Galicia"), ("con débito galicia", "Galicia"), ("con la cuenta santander", "Santander"),
    ("no, fue con efectivo", "Efectivo Pesos"), ("efectivo", "Efectivo Pesos"),
    ("ninguna, fue con efectivo", "Efectivo Pesos"),
]


@pytest.mark.parametrize("respuesta,con_que", CONTESTA)
def test_contestar_con_que_fue_una_compra(db, decir, respuesta, con_que):
    assert decir("gasté 90000 con la visa", _ia((90000, SUPER, "visa"))) == "¿Con qué tarjeta fue?" + MENU_VISAS
    propuesta = decir(respuesta)
    if "¿De qué cuenta" in propuesta:
        decir("galicia")
    decir("sí")
    assert _compras(db) == [(90000, con_que, HOY)]


@pytest.mark.parametrize("respuesta,con_que", CONTESTA)
def test_contestar_con_que_fue_una_lista(db, decir, respuesta, con_que):
    decir("5000 super y 7000 verdu con la visa", _dos("visa", "visa"))
    propuesta = decir(respuesta)
    if "¿De qué cuenta" in propuesta:
        decir("galicia")
    decir("sí")
    assert _compras(db) == [(5000, con_que, HOY), (7000, con_que, HOY)]


@pytest.mark.parametrize("respuesta", ["con ninguna", "no usé tarjeta", "sin tarjeta", "no fue con tarjeta"])
def test_con_ninguna_propone_la_cuenta_de_siempre(db, decir, respuesta):
    decir("5000 super y 7000 verdu con la visa", _dos("visa", "visa"))
    assert decir(respuesta).startswith("¿Anoto estos 2 gastos desde Galicia?")
    decir("sí")
    assert _compras(db) == [(5000, "Galicia", HOY), (7000, "Galicia", HOY)]


# ---------------------------------------------------------------- corregir la propuesta
@pytest.mark.parametrize("cuotas", [1, 3])
@pytest.mark.parametrize(
    "corrige",
    [
        "sí, pero con la visa galicia", "si pero con la visa galicia", "sip, con la visa galicia",
        "dale pero con la visa galicia", "ok, con la visa galicia", "bueno, pero fue con la visa galicia",
        "perdón, con la visa galicia", "no, compré con la visa galicia", "no, la compré con la visa galicia",
        "lo pagué con la visa galicia", "no usé la amex, usé la visa galicia", "no, usé la visa galicia",
        "no era con la amex sino con la visa galicia", "no tengo la amex, fue con la visa galicia",
        "fue con la visa galicia no con la amex", "era la visa galicia no la amex",
        "cambiala por la visa galicia", "visa galicia", "nono con la visa galicia",
    ],
)
def test_cambiar_la_tarjeta_de_la_propuesta(db, decir, corrige, cuotas):
    decir("gasté 90000 con la amex", _ia((90000, SUPER, "amex"), num_cuotas=cuotas))
    assert "Visa Galicia" in decir(corrige)
    decir("sí")
    assert _compras(db) == [(90000, VISA_GAL, HOY)]


@pytest.mark.parametrize("corrige", ["no era con la amex", "no fue con la amex", "no tengo la amex",
                                     "ya no tengo la amex", "no usé la amex", "la amex no", "no, con otra",
                                     "no fue con esa tarjeta"])
def test_si_no_fue_con_esa_pregunta_con_cual(db, decir, corrige):
    decir("gasté 90000 con la amex", _ia((90000, SUPER, "amex")))
    assert decir(corrige) == "¿Con qué tarjeta fue?" + MENU_VISAS
    decir("1")
    decir("sí")
    assert _compras(db) == [(90000, VISA_GAL, HOY)]


@pytest.mark.parametrize("otra_cosa", ["además gasté 3000 con la visa galicia",
                                       "no, además gasté 3000 con la visa galicia",
                                       "gasté 3000 con la visa galicia"])
def test_otra_compra_no_corrige_la_propuesta(db, decir, otra_cosa):
    decir("gasté 90000 con la amex", _ia((90000, SUPER, "amex")))
    assert decir(otra_cosa, _ia((3000, SUPER, "visa galicia"))).startswith("$3.000")


@pytest.mark.parametrize("cuotas", [0, 1, 3])
@pytest.mark.parametrize("respuesta,dia", [
    ("sí, pero fue ayer", 27), ("si pero fue ayer", 27), ("sí, era ayer", 27), ("sí fue ayer", 27),
    ("sip, fue ayer", 27), ("dale, pero fue ayer", 27), ("ok pero fue ayer", 27), ("bien, pero fue ayer", 27),
    ("joya pero fue ayer", 27), ("listo, pero fue ayer", 27), ("bueno, pero era de ayer", 27),
    ("perfecto, pero fue ayer", 27), ("pero fue ayer", 27), ("sí pero la compra fue ayer", 27),
    ("anotalo, pero fue ayer", 27), ("sí, pero fue el 26/12", 26), ("dale, pero era el 26/12", 26),
    ("ok, pero la compra fue el 26/12 a la noche", 26), ("sí, pero fue anteayer", 26),
])
def test_acepta_pero_corrige_la_fecha(db, decir, respuesta, dia, cuotas):
    """0 es un gasto común sin confirmar, desde una cuenta."""
    if cuotas:
        decir("gasté 90000 con la amex", _ia((90000, SUPER, "amex"), num_cuotas=cuotas))
    else:
        decir("gasté 90000 con la amex", _ia((90000, SUPER, "amex")))
        assert decir("no, con débito galicia").startswith("¿Anoto $90.000 en Supermercado desde Galicia")
    assert ("(ayer" if dia == 27 else "26/12") in decir(respuesta)
    decir("sí")
    assert _compras(db) == [(90000, AMEX if cuotas else "Galicia", date(2026, 12, dia))]


# ---------------------------------------------------------------- las cuotas nunca son el monto
@pytest.mark.parametrize(
    "mensaje,cantidad,monto_cuota",
    [
        ("no, eran 6 cuotas", 6, None), ("eran 6 cuotas", 6, None), ("en 6 cuotas", 6, None),
        ("6 cuotas", 6, None), ("eran seis cuotas", 6, None), ("eran 6 pagos", 6, None),
        ("eran 6 cuotas no 3", 6, None), ("no eran 3 cuotas, eran 6", 6, None),
        ("no eran 3 eran 6 cuotas", 6, None), ("no eran 3 cuotas", None, None),
        ("no, fue en un pago", 1, None), ("sin cuotas", 1, None), ("no era en cuotas", 1, None),
        ("eran 6 cuotas de 15000", 6, 15000), ("eran 6 cuotas de 15 lucas", 6, 15000),
    ],
)
def test_cuantas_cuotas_dice(mensaje, cantidad, monto_cuota):
    dichas = cuotas_dichas(normalizar_texto(mensaje))
    assert (dichas.cantidad, dichas.monto_cuota) == (cantidad, monto_cuota)


@pytest.mark.parametrize("mensaje", ["eran 6000", "no, eran 80000", "fue el 6/12", "eran 6 dólares",
                                     "la cuota era de 30000"])
def test_no_habla_de_cuantas_cuotas(mensaje):
    assert cuotas_dichas(normalizar_texto(mensaje)) is None


@pytest.mark.parametrize("antes", [1, 3])
@pytest.mark.parametrize(
    "corrige,total,cuotas",
    [
        ("no, eran 6 cuotas", 90000, 6), ("eran 6 cuotas", 90000, 6), ("sí, pero en 6 cuotas", 90000, 6),
        ("eran seis cuotas", 90000, 6), ("eran 6 pagos", 90000, 6), ("perdón, eran 6 cuotas", 90000, 6),
        ("eran 6 cuotas de 20000", 120000, 6), ("no, 80000 en 6 cuotas", 80000, 6),
        ("no, fue en un pago", 90000, 1),
    ],
)
def test_cambiar_las_cuotas_de_la_propuesta(db, decir, corrige, total, cuotas, antes):
    decir("gasté 90000 con la amex", _ia((90000, SUPER, "amex"), num_cuotas=antes))
    decir(corrige)
    decir("sí")
    assert _compras(db) == [(total, AMEX, HOY)]
    hijas = db.execute(select(Transaccion).where(Transaccion.es_cuota_hija.is_(True))).scalars().all()
    assert len(hijas) == cuotas


def test_las_cuotas_de_una_lista_sin_anotar(db, decir):
    decir("5000 super con la amex y 7000 verdu con la amex", _dos("amex", "amex"))
    assert decir("eran 6 cuotas") == "Las cuotas no se cambian por acá. Mandame el gasto de nuevo, con las cuotas."
    assert _compras(db) == []
