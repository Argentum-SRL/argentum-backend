# -*- coding: utf-8 -*-
"""
Pruebas del lector puro de cobros por WhatsApp (sueldos S5, cobros_texto_wpp).

Cubre los 10 grupos de leer_cobro (con errores de tipeo, sin tildes, en mayúsculas y con
montos en palabras), formas sueltas, dos formas, montos sueltos, respuestas a "¿Ya cobraste?",
frase_forma y 25+ frases que NO deben interceptarse para seguir anotándose igual que hoy.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.routers.whatsapp.cobros_texto_wpp import (
    FormaLeida,
    frase_forma,
    leer_cobro,
    leer_dos_formas,
    leer_forma,
    leer_monto_suelto,
    leer_respuesta_ya_cobraste,
)

HOY = date(2026, 12, 21)
AYER = HOY - timedelta(days=1)


# ---------------------------------------------------------------- 1. cuando (>= 10)


@pytest.mark.parametrize(
    "texto",
    [
        "¿cuándo cobro?",
        "cuando cobro",
        "CUANDO ME PAGAN",
        "¿cuándo me depositan?",
        "cuando me toca cobrar",
        "qué día cobro",
        "que dia me pagan",
        "cuánto falta para cobrar",
        "cuanto falta para que cobre",
        "cuánto me falta para cobrar",
        "cuántos días faltan para cobrar",
        "falta mucho para cobrar",
        "cuándo es mi próximo cobro",
        "cuándo entra el sueldo",
        "cuando me cae la jubi",
        "cuando cobro la quincena",
        "cuanto me queda hasta que cobre",
        "sabés cuándo cobro",
        "me decís cuándo cobro",
        "¿ya cobré?",
        "¿ya me pagaron?",
        "¿me depositaron?",
        "cuadno cobor?",
        "kuando entra la jubilasion?",
    ],
)
def test_cuando(texto):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "cuando"


# ---------------------------------------------------------------- 2. varios (>= 10)


@pytest.mark.parametrize(
    "texto, cuantos, cant_formas",
    [
        ("tengo dos trabajos", 2, 0),
        ("tengo 2 laburos", 2, 0),
        ("tengo tres trabajos", 3, 0),
        ("tengo 3 laburos", 3, 0),
        ("tengo más de un trabajo", 2, 0),
        ("cobro de dos lados", 2, 0),
        ("cobro en dos lugares", 2, 0),
        ("cobro dos sueldos", 2, 0),
        ("trabajo en dos lugares", 2, 0),
        ("TENGO DOS COBROS", 2, 0),
        ("tengo dos trabjos", 2, 0),
        ("tengo dos trabajos, uno cobro el 5 y el otro los viernes", 2, 2),
    ],
)
def test_varios(texto, cuantos, cant_formas):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "varios"
    assert p.cuantos == cuantos
    assert len(p.formas or []) == cant_formas


# ---------------------------------------------------------------- 3. termino (>= 10)


@pytest.mark.parametrize(
    "texto, cambio, concepto",
    [
        ("cambié de trabajo", True, None),
        ("cambie de laburo", True, None),
        ("cambie de trabjo", True, None),
        ("me quedé sin trabajo", False, None),
        ("me quede sin laburo", False, None),
        ("perdí el trabajo", False, None),
        ("me echaron", False, None),
        ("me echaron del trabajo", False, None),
        ("me despidieron", False, None),
        ("me rajaron", False, None),
        ("renuncié", False, None),
        ("renuncié al trabajo", False, None),
        ("dejé el trabajo", False, None),
        ("ya no trabajo más", False, None),
        ("no trabajo más ahí", False, None),
        ("ya no cobro ahí", False, None),
        ("ya no cobro más", False, None),
        ("no cobro más ahí", False, None),
        ("ya no cobro la jubi", False, "Jubilación"),
        ("ya no cobro el alquiler", False, "Alquiler"),
        ("se me terminó el trabajo", False, None),
    ],
)
def test_termino(texto, cambio, concepto):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "termino"
    assert p.cambio is cambio
    assert p.concepto == concepto


# ---------------------------------------------------------------- 4. todavia_no / no_este_mes (>= 10)


@pytest.mark.parametrize(
    "texto, accion",
    [
        ("todavía no cobré", "todavia_no"),
        ("todabia no cobre", "todavia_no"),
        ("aún no cobré", "todavia_no"),
        ("no cobré todavía", "todavia_no"),
        ("no cobré", "todavia_no"),
        ("todavía no me pagaron", "todavia_no"),
        ("NO ME PAGARON", "todavia_no"),
        ("no me pagaron el sueldo", "todavia_no"),
        ("todavía no me depositaron", "todavia_no"),
        ("no me deposiraton", "todavia_no"),
        ("me deben la quincena", "todavia_no"),
        ("me deben el sueldo", "todavia_no"),
        ("me deben el mes", "todavia_no"),
        ("me deben dos quincenas", "todavia_no"),
        ("se atrasaron", "todavia_no"),
        ("se atrasaron con el pago", "todavia_no"),
        ("se atrasó el sueldo", "todavia_no"),
        ("están atrasados con el sueldo", "todavia_no"),
        ("me pagan la semana que viene", "todavia_no"),
        ("me pagan más adelante", "todavia_no"),
        ("no me entró el sueldo", "todavia_no"),
        ("este mes no cobro", "no_este_mes"),
        ("este mes no cobré", "no_este_mes"),
    ],
)
def test_todavia_no_y_no_este_mes(texto, accion):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == accion


# ---------------------------------------------------------------- 5. arranque (>= 10)


@pytest.mark.parametrize(
    "texto, accion, dia",
    [
        ("que mi mes arranque cuando cobro", "arranca_cobro", None),
        ("quiero que mi mes empiece cuando cobro", "arranca_cobro", None),
        ("que el mes arranque cuando cobro", "arranca_cobro", None),
        ("arrancá mi mes cuando cobro", "arranca_cobro", None),
        ("mi mes empieza cuando cobro", "arranca_cobro", None),
        ("que arranque cuando cobro", "arranca_cobro", None),
        ("contá mi mes desde que cobro", "arranca_cobro", None),
        ("que arranque siempre el 1", "arranca_siempre", 1),
        ("que mi mes arranque el 5", "arranca_siempre", 5),
        ("mi mes empieza siempre el 1", "arranca_siempre", 1),
        ("quiero que mi mes empiece el primero", "arranca_siempre", 1),
        ("que arranque siempre el mismo día", "arranca_siempre", None),
        ("que mi mes no arranque cuando cobro", "arranca_siempre", None),
    ],
)
def test_arranque(texto, accion, dia):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == accion
    assert p.dia == dia


# ---------------------------------------------------------------- 6. precio y pregunta con monto


@pytest.mark.parametrize(
    "texto, monto",
    [
        ("cobro 500 por el corte", "500"),
        ("cobro 5 mil la hora", "5000"),
        ("cobro cinco mil la hora", "5000"),
        ("cobro 10 mil por clase", "10000"),
        ("cobro 8 lucas por hora", "8000"),
        ("cobro 3000 cada viaje", "3000"),
        ("yo cobro 500 el corte", "500"),
        ("¿cobré 500 mil?", "500000"),
        ("¿me pagaron 300 mil?", "300000"),
        ("¿me depositaron un palo?", "1000000"),
    ],
)
def test_precio(texto, monto):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "precio"
    assert p.monto == Decimal(monto)


# ---------------------------------------------------------------- 7. adelanto (>= 10)


@pytest.mark.parametrize(
    "texto, concepto, monto",
    [
        ("me dieron un adelanto", "adelanto", None),
        ("pedí un adelanto", "adelanto", None),
        ("saqué un adelanto de sueldo", "adelanto", None),
        ("me adelantaron el sueldo", "adelanto", None),
        ("me dieron un vale", "vale", None),
        ("me dieron un vale de 50 mil", "vale", "50000"),
        ("me dieron un vale de cincuenta mil", "vale", "50000"),
        ("pedí un vale de 30 mil", "vale", "30000"),
        ("saqué un vale", "vale", None),
        ("cobré un adelanto de 50 mil", "adelanto", "50000"),
        ("cobré un vale de 20 lucas", "vale", "20000"),
    ],
)
def test_adelanto(texto, concepto, monto):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "adelanto"
    assert p.concepto == concepto
    assert p.monto == (Decimal(monto) if monto else None)


# ---------------------------------------------------------------- 8. parte (>= 10)


@pytest.mark.parametrize(
    "texto, monto, concepto, fecha",
    [
        ("me pagaron la mitad", None, None, None),
        ("me dieron una parte", None, None, None),
        ("cobré la mitad", None, None, None),
        ("me depositaron la mitad del sueldo", None, "Sueldo", None),
        ("me pagaron una parte nomás", None, None, None),
        ("me pagaron media quincena", None, None, None),
        ("me dieron algo a cuenta", None, None, None),
        ("me pagaron a cuenta", None, None, None),
        ("cobré una parte de la quincena", None, None, None),
        ("me pagaron la mitad, 400 mil", "400000", None, None),
        ("me dieron una parte: 200 lucas ayer", "200000", None, AYER),
        ("me dieron 100 mil a cuenta del sueldo", "100000", "Sueldo", None),
        ("me pagaron 400 mil, la mitad del sueldo", "400000", "Sueldo", None),
        ("me pagaron 200 mil a cuenta", "200000", None, None),
        ("me pagaron la mitad, trescientos mil", "300000", None, None),
    ],
)
def test_parte(texto, monto, concepto, fecha):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "parte"
    assert p.monto == (Decimal(monto) if monto else None)
    assert p.concepto == concepto
    assert p.fecha == fecha


# ---------------------------------------------------------------- 9. monto_falta (>= 10)


@pytest.mark.parametrize(
    "texto, concepto, fecha",
    [
        ("cobré", None, None),
        ("ya cobré", None, None),
        ("cobré hoy", None, HOY),
        ("cobré ayer", None, AYER),
        ("cobré el sueldo", "Sueldo", None),
        ("me pagaron", None, None),
        ("me pagaron la quincena", None, None),
        ("ya me pagaron", None, None),
        ("me depositaron", None, None),
        ("me depositaron el sueldo", "Sueldo", None),
        ("me cayó el sueldo", "Sueldo", None),
        ("me cayó la jubi", "Jubilación", None),
        ("me entró la asignación", "Asignación", None),
        ("me dieron el sueldo en mano", "Sueldo", None),
        ("cobré la jubi ayer", "Jubilación", AYER),
    ],
)
def test_monto_falta(texto, concepto, fecha):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "monto_falta"
    assert p.concepto == concepto
    assert p.fecha == fecha


# ---------------------------------------------------------------- 10. forma (>= 15)


@pytest.mark.parametrize(
    "texto, esperado",
    [
        ("cobro del 1 al 10", FormaLeida("mes", desde_dia=1, hasta_dia=10)),
        ("cobro entre el 1 y el 10", FormaLeida("mes", desde_dia=1, hasta_dia=10)),
        ("cobro desde el 1 hasta el 10", FormaLeida("mes", desde_dia=1, hasta_dia=10)),
        ("cobro del 28 al 3", FormaLeida("mes", desde_dia=28, hasta_dia=3)),
        ("cobro 1 al 10", FormaLeida("mes", desde_dia=1, hasta_dia=10)),
        ("cobro a principio de mes", FormaLeida("mes", desde_dia=1, hasta_dia=10)),
        ("cobro los primeros 5 días", FormaLeida("mes", desde_dia=1, hasta_dia=5)),
        ("cobro a mitad de mes", FormaLeida("mes", desde_dia=10, hasta_dia=20)),
        ("cobro el 5", FormaLeida("mes", regla="5")),
        ("COBRO EL 5 DE CADA MES", FormaLeida("mes", regla="5")),
        ("cobro el primero", FormaLeida("mes", regla="1")),
        ("cobro el quince", FormaLeida("mes", regla="15")),
        ("cobro el 5 o el día hábil anterior", FormaLeida("mes", regla="5", ajuste="anterior")),
        ("cobro el 5 si cae feriado, antes", FormaLeida("mes", regla="5", ajuste="anterior")),
        ("cobro el 5 o el siguiente día hábil", FormaLeida("mes", regla="5", ajuste="posterior")),
        ("cobro el último día hábil", FormaLeida("mes", regla="ultimo_dia_habil")),
        ("cobro el ultmo dia avil", FormaLeida("mes", regla="ultimo_dia_habil")),
        ("cobro el primer día hábil", FormaLeida("mes", regla="primer_dia_habil")),
        ("cobro el 4to día hábil", FormaLeida("mes", regla="dia_habil_4")),
        ("cobro el 5° día hábil", FormaLeida("mes", regla="dia_habil_5")),
        ("cobro el quinto dia habil del mes", FormaLeida("mes", regla="dia_habil_5")),
        ("cobro a fin de mes", FormaLeida("mes", regla="ultimo_dia_habil")),
        ("cobro el último viernes del mes", FormaLeida("mes", regla="ultimo_viernes")),
        ("me pagan por quincena", FormaLeida("quincena")),
        ("me pagan por quinsena", FormaLeida("quincena")),
        ("cobro por qincena", FormaLeida("quincena")),
        ("cobro el 5 y el 20", FormaLeida("quincena", desde_dia=5, hasta_dia=20)),
        ("cobro la quincena el 5 y el 20", FormaLeida("quincena", desde_dia=5, hasta_dia=20)),
        ("cobro los viernes", FormaLeida("semana", dia_semana=4)),
        ("cobro los vierne", FormaLeida("semana", dia_semana=4)),
        ("cobro por semana", FormaLeida("semana")),
        ("cobro cada 14 días", FormaLeida("cada_14")),
        ("cobro semana por medio", FormaLeida("cada_14")),
        ("cobro un viernes por medio", FormaLeida("cada_14", dia_semana=4)),
        ("cobro por changa", FormaLeida("dia_o_trabajo")),
        ("hago changas", FormaLeida("dia_o_trabajo")),
        ("soy jornalero", FormaLeida("dia_o_trabajo")),
        ("cobro 900 mil por mes", FormaLeida("mes")),
        ("cobro 900 mil el 5", FormaLeida("mes", regla="5")),
        ("no tengo fecha fija", FormaLeida("sin_fecha")),
        ("cobro cuando pueden", FormaLeida("sin_fecha")),
        ("mi sueldo entra el 5", FormaLeida("mes", regla="5", nombre="Sueldo")),
        ("la jubi la cobro el 10", FormaLeida("mes", regla="10", nombre="Jubilación")),
        ("che, te cuento que cobro el 5, gracias", FormaLeida("mes", regla="5")),
    ],
)
def test_forma(texto, esperado):
    p = leer_cobro(texto, HOY)
    assert p is not None and p.accion == "forma"
    assert p.forma == esperado


# ---------------------------------------------------------------- negativos (>= 25)


@pytest.mark.parametrize(
    "texto",
    [
        "cobré 300 de un cliente",
        "pagué la quincena de la señora que limpia",
        "me cobraron 2 mil de más",
        "cobro revertido 500",
        "cobré 900",
        "me depositaron 850 mil",
        "le pagué la mitad a Juan",
        "cobro 5000",
        "gasté 5000 en el kiosco",
        "me pagaron 50 mil por el laburo",
        "cobré el alquiler 300 mil",
        "me cobraron el alquiler",
        "la quincena",
        "Juan me debe 20 mil",
        "cobré 20 mil de propina",
        "hoy",
        "sí",
        "no",
        "el 5",
        "1",
        "me quedé sin plata",
        "cambié 100 dólares",
        "¿cuánto cobro de intereses?",
        "dejé el auto en el taller 50 mil",
        "tengo dos trabajos para entregar",
        "pagué el adelanto del auto 200 mil",
        "cuándo cobra mi hermano",
        "Juan me debe la quincena",
        "me deben 5 mil",
        "me deben plata",
        "cobro 300 de un cliente",
        "me dieron un adelanto de 300 mil",
        "pedí un adelanto de sueldo de 300 mil",
        "me dieron un vale de compra",
        "me dieron un vale del super",
        "me dieron un vale de descuento",
        "me dieron un vale de coto",
        "me dieron un vale para comprar",
        "Juan me pagó la mitad",
        "el cliente me dio 50 mil a cuenta",
        "me pagaron la mitad del alquiler del depto",
        "me pagaron la quincena 300 mil",
        "me depositaron 850 mil del sueldo",
        "cobro el 5 de enero",
        "cobro el 5/1",
        "cobro el viernes que viene",
        "cobro este viernes",
        "mi señora cobra el 5",
        "cobro la cuota del club los viernes",
        "cobro el 32",
        "cobro del 0 al 10",
        "a" * 121,
    ],
)
def test_no_es_de_cobros(texto):
    assert leer_cobro(texto, HOY) is None


# ---------------------------------------------------------------- helpers públicos


def test_leer_forma_suelta_y_dos_formas():
    assert leer_forma("del 1 al 10", suelta=True) == FormaLeida("mes", desde_dia=1, hasta_dia=10)
    assert leer_forma("los viernes", suelta=True) == FormaLeida("semana", dia_semana=4)
    assert leer_forma("el 5", suelta=True) == FormaLeida("mes", regla="5")
    assert leer_forma("quincena", suelta=True) == FormaLeida("quincena")
    assert leer_forma("el 5", suelta=False) is None

    assert leer_dos_formas("uno del 1 al 10 y el otro los viernes") == [
        FormaLeida("mes", desde_dia=1, hasta_dia=10),
        FormaLeida("semana", dia_semana=4),
    ]
    assert leer_dos_formas("el primero el 5 y el segundo el 20") == [
        FormaLeida("mes", regla="5"),
        FormaLeida("mes", regla="20"),
    ]
    assert leer_dos_formas("uno cobro el 5, el otro por semana") == [
        FormaLeida("mes", regla="5"),
        FormaLeida("semana"),
    ]
    assert leer_dos_formas("el 5 y el 20") is None


def test_leer_monto_suelto():
    assert leer_monto_suelto("850000", HOY) == (Decimal("850000"), None, None)
    assert leer_monto_suelto("fueron 850 mil ayer", HOY) == (Decimal("850000"), None, AYER)
    assert leer_monto_suelto("ochocientos cincuenta mil", HOY) == (Decimal("850000"), None, None)
    assert leer_monto_suelto("palo y medio en galicia", HOY) == (Decimal("1500000"), None, None)
    assert leer_monto_suelto("850 mil al mercado pago", HOY) == (Decimal("850000"), None, None)
    assert leer_monto_suelto("850 mil a la cuenta de uala", HOY) == (Decimal("850000"), None, None)
    assert leer_monto_suelto("500 dólares", HOY) == (Decimal("500"), "USD", None)
    assert leer_monto_suelto("gasté 850 en el kiosco", HOY) is None
    assert leer_monto_suelto("850 de nafta", HOY) is None


def test_leer_respuesta_ya_cobraste():
    assert leer_respuesta_ya_cobraste("sí", HOY).accion == "si"
    assert leer_respuesta_ya_cobraste("ya", HOY).accion == "si"
    assert leer_respuesta_ya_cobraste("si ya cobré", HOY).accion == "si"
    assert leer_respuesta_ya_cobraste("ya me pagaron", HOY).accion == "si"
    r_ayer = leer_respuesta_ya_cobraste("sí, ayer", HOY)
    assert (r_ayer.accion, r_ayer.fecha, r_ayer.monto) == ("si", AYER, None)
    r_hoy = leer_respuesta_ya_cobraste("hoy", HOY)
    assert (r_hoy.accion, r_hoy.fecha) == ("si", HOY)

    r_m = leer_respuesta_ya_cobraste("850 mil ayer", HOY)
    assert (r_m.accion, r_m.monto, r_m.fecha) == ("si", Decimal("850000"), AYER)
    r_sm = leer_respuesta_ya_cobraste("sí, 850 mil", HOY)
    assert (r_sm.accion, r_sm.monto) == ("si", Decimal("850000"))

    r_p = leer_respuesta_ya_cobraste("una parte, 300 mil", HOY)
    assert (r_p.accion, r_p.monto) == ("parte", Decimal("300000"))
    assert leer_respuesta_ya_cobraste("la mitad", HOY).accion == "parte"
    assert leer_respuesta_ya_cobraste("todavía no", HOY).accion == "todavia_no"
    assert leer_respuesta_ya_cobraste("nop", HOY).accion == "todavia_no"
    assert leer_respuesta_ya_cobraste("este mes no", HOY).accion == "no_este_mes"

    assert leer_respuesta_ya_cobraste("cobré 850 mil ayer", HOY) is None
    assert leer_respuesta_ya_cobraste("me pagaron 850 mil", HOY) is None


def test_frase_forma():
    assert frase_forma(FormaLeida("mes", regla="5")) == "el 5 de cada mes"
    assert frase_forma(FormaLeida("mes", desde_dia=1, hasta_dia=10)) == "entre el 1 y el 10"
    assert frase_forma(FormaLeida("mes", regla="ultimo_dia_habil")) == "el último día hábil"
    assert frase_forma(FormaLeida("mes", regla="dia_habil_2")) == "el 2.º día hábil"
    assert frase_forma(FormaLeida("quincena")) == "por quincena"
    assert frase_forma(FormaLeida("quincena", desde_dia=5, hasta_dia=20)) == "el 5 y el 20"
    assert frase_forma(FormaLeida("semana", dia_semana=4)) == "todos los viernes"
    assert frase_forma(FormaLeida("cada_14")) == "cada 14 días"
    assert frase_forma(FormaLeida("dia_o_trabajo")) == "por día o por trabajo"
    assert frase_forma(FormaLeida("sin_fecha")) == "sin fecha fija"
