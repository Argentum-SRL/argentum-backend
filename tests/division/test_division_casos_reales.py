"""
7.14 D0 — Calculadora rápida con casos de la vida real: cena, asado, cumpleaños, delivery,
pareja y chicos, propina, descuento, regalo, alquiler, fútbol. Los resultados están sacados a
mano (la cuenta está al lado de cada caso) y la suma de las partes siempre da el total.
"""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.services.division import errores
from app.services.division.calculadora import (
    ConsumoIn,
    CuentaIn,
    ExtraIn,
    PersonaIn,
    dividir_cuenta,
)
from app.services.division.errores import ErrorDivision

ITEMS, PARTES = ModoReparto.ITEMS, ModoReparto.PARTES
PORCENTAJE, MONTOS = ModoReparto.PORCENTAJE, ModoReparto.MONTOS
PROPINA, CUBIERTO = TipoExtra.PROPINA, TipoExtra.CUBIERTO
ENVIO = TipoExtra.ENVIO


def P(nombre: str, puso="0", **kw) -> PersonaIn:
    for campo in ("peso", "valor"):
        if campo in kw:
            kw[campo] = D(kw[campo])
    return PersonaIn(nombre, D(puso), **kw)


def C(monto: str, *consumen: str) -> ConsumoIn:
    return ConsumoIn(D(monto), consumen)


def E(tipo: TipoExtra, monto: str, forma=None) -> ExtraIn:
    return ExtraIn(tipo, D(monto), forma)


def _cuenta(personas, modo=ModoReparto.IGUALES, **kw) -> CuentaIn:
    for campo in ("total", "cuenta", "propina_porcentaje"):
        if campo in kw:
            kw[campo] = D(kw[campo])
    return CuentaIn(personas=personas, modo=modo, **kw)


# (nombre, cuenta, partes en orden, pases)
CASOS = [
    # 38.000/3 + 4.000/5 = 13.466,67; 18.000/2 + 800 = 9.800. La cena que trajo Sebastián.
    ("cena de cinco amigas, dos ponen", _cuenta(
        [P("Yo", "40000"), P("Ángela", "20000"), P("Dafne"), P("Natalia"), P("Andrea")], ITEMS,
        consumos=[C("38000", "Yo", "Ángela", "Dafne"), C("18000", "Natalia", "Andrea")],
        extras=[E(ENVIO, "2000"), E(PROPINA, "2000", FormaExtra.IGUALES)],
    ), "13466.67 13466.67 13466.66 9800 9800", [
        ("Dafne", "Yo", "13466.66"), ("Natalia", "Yo", "9800"),
        ("Andrea", "Ángela", "6533.33"), ("Andrea", "Yo", "3266.67"),
    ]),
    ("uno paga por tres", _cuenta([P("Ana", "10000"), P("Beto"), P("Caro")]),
     "3333.34 3333.33 3333.33", [("Beto", "Ana", "3333.33"), ("Caro", "Ana", "3333.33")]),
    # Carne 30.000/4 = 7.500; bebida 12.000/3 = 4.000.
    ("asado con uno que no toma", _cuenta(
        [P("Ana", "30000"), P("Beto", "12000"), P("Caro"), P("Dani")], ITEMS,
        consumos=[C("30000"), C("12000", "Ana", "Beto", "Caro")],
    ), "11500 11500 11500 7500", [
        ("Caro", "Ana", "11500"), ("Dani", "Ana", "7000"), ("Dani", "Beto", "500"),
    ]),
    # 60.000/5 = 12.000; lo de Flor (12.000) entre 4 = 3.000 más cada uno.
    ("cumpleaños: la homenajeada no paga", _cuenta(
        [P("Flor", no_paga=True), P("Gabi", "60000"), P("Hugo"), P("Inés"), P("Juan")]
    ), "0 15000 15000 15000 15000", [
        ("Hugo", "Gabi", "15000"), ("Inés", "Gabi", "15000"), ("Juan", "Gabi", "15000"),
    ]),
    # Flor consumió 9.000: 4.500 más para cada uno.
    ("cumpleaños por consumo", _cuenta(
        [P("Flor", no_paga=True), P("Ana"), P("Beto")], ITEMS,
        consumos=[C("9000", "Flor"), C("10000", "Ana"), C("20000", "Beto")],
    ), "0 14500 24500", []),
    # Con propina de 4.000 (10%): 11.000, 11.000 y 22.000; los 11.000 de Flor entre 2.
    ("cumpleaños por consumo con propina", _cuenta(
        [P("Flor", no_paga=True), P("Ana"), P("Beto")], ITEMS, propina_porcentaje="10",
        consumos=[C("10000", "Flor"), C("10000", "Ana"), C("20000", "Beto")],
    ), "0 16500 27500", []),
    # Cubierto de 1.000 por persona: Flor 10.000, que ponen los otros dos.
    ("cumpleaños por consumo con cubierto", _cuenta(
        [P("Flor", no_paga=True), P("Ana"), P("Beto")], ITEMS, extras=[E(CUBIERTO, "3000")],
        consumos=[C("9000", "Flor"), C("10000", "Ana"), C("20000", "Beto")],
    ), "0 16000 26000", []),
    ("una pareja cuenta doble", _cuenta(
        [P("Mar y Teo", peso="2"), P("Leo", "50000"), P("Mía")]
    ), "25000 12500 12500", [("Mar y Teo", "Leo", "25000"), ("Mía", "Leo", "12500")]),
    # 2,5 + 2 + 1 = 5,5 partes de 20.000.
    ("familia con un chico que cuenta la mitad", _cuenta(
        [P("Familia Paz", peso="2.5"), P("Familia Ríos", peso="2"), P("Caro")], total="110000"
    ), "50000 40000 20000", []),
    # Botella de 9.000: dos partes de la pareja y una de Leo.
    ("la pareja también cuenta doble en un consumo", _cuenta(
        [P("Mar y Teo", peso="2"), P("Leo"), P("Mía")], ITEMS,
        consumos=[C("9000", "Mar y Teo", "Leo"), C("5000", "Mía")],
    ), "6000 3000 5000", []),
    ("propina del 10% según lo que pidió cada uno", _cuenta(
        [P("Ana"), P("Beto")], ITEMS, propina_porcentaje="10",
        consumos=[C("20000", "Ana"), C("30000", "Beto")],
    ), "22000 33000", []),
    ("cubierto por persona", _cuenta(
        [P("Ana"), P("Beto")], ITEMS, extras=[E(CUBIERTO, "4000")],
        consumos=[C("20000", "Ana"), C("30000", "Beto")],
    ), "22000 32000", []),
    # 50.000 + 4.000 de cubierto + 5.000 de propina (10% de lo pedido, sin el cubierto).
    ("cubierto y propina juntos", _cuenta(
        [P("Ana"), P("Beto", "59000")], ITEMS, extras=[E(CUBIERTO, "4000")],
        propina_porcentaje="10", consumos=[C("20000", "Ana"), C("30000", "Beto")],
    ), "24000 35000", [("Ana", "Beto", "24000")]),
    ("delivery con envío", _cuenta(
        [P("Ana", "21500"), P("Beto")], ITEMS, extras=[E(ENVIO, "1500")],
        consumos=[C("12000", "Ana"), C("8000", "Beto")],
    ), "12750 8750", [("Beto", "Ana", "8750")]),
    ("descuento del 20% en el total", _cuenta(
        [P("Ana", "40000"), P("Beto")], ITEMS,
        consumos=[C("20000", "Ana"), C("30000", "Beto")],
    ), "16000 24000", [("Beto", "Ana", "24000")]),
    ("algo que nadie anotó", _cuenta(
        [P("Ana"), P("Beto")], ITEMS, total="55000",
        consumos=[C("20000", "Ana"), C("30000", "Beto")],
    ), "22000 33000", []),
    # (36.000 − 6.000)/3 = 10.000.
    ("Hanna tomó dos tragos más", _cuenta(
        [P("Ana", "36000"), P("Beto"), P("Hanna", valor="6000")]
    ), "10000 10000 16000", [("Hanna", "Ana", "16000"), ("Beto", "Ana", "10000")]),
    # (30.000 + 3.000)/3 = 11.000.
    ("Juan comió menos", _cuenta(
        [P("Ana"), P("Beto"), P("Juan", valor="-3000")], total="30000"
    ), "11000 11000 8000", []),
    ("Emma pagó el súper pero Leo puso 10", _cuenta([P("Emma", "40"), P("Leo", "10")]),
     "25 25", [("Leo", "Emma", "15")]),
    ("pizza por porciones", _cuenta(
        [P("Ana", "16000", valor="3"), P("Beto", valor="3"), P("Caro", valor="2")], PARTES
    ), "6000 6000 4000", [("Beto", "Ana", "6000"), ("Caro", "Ana", "4000")]),
    ("uno no comió pizza", _cuenta(
        [P("Ana", "16000", valor="1"), P("Beto", valor="1"), P("Caro", valor="0")], PARTES
    ), "8000 8000 0", [("Beto", "Ana", "8000")]),
    ("alquiler 60 y 40", _cuenta(
        [P("Ana", "500000", valor="60"), P("Beto", valor="40")], PORCENTAJE
    ), "300000 200000", [("Beto", "Ana", "200000")]),
    ("un tercio cada uno, en porcentaje", _cuenta(
        [P("Ana", valor="33.33"), P("Beto", valor="33.33"), P("Caro", valor="33.33")],
        PORCENTAJE, total="100",
    ), "33.34 33.33 33.33", []),
    ("cada uno con su monto", _cuenta(
        [P("Ana", valor="12500"), P("Beto", "30000", valor="17500")], MONTOS
    ), "12500 17500", [("Ana", "Beto", "12500")]),
    ("Ana pone 5.000 y el resto a medias", _cuenta(
        [P("Ana", valor="5000"), P("Beto", "20000"), P("Caro")], MONTOS
    ), "5000 7500 7500", [("Caro", "Beto", "7500"), ("Ana", "Beto", "5000")]),
    ("montos a mano sin total", _cuenta(
        [P("Ana", valor="1000.50"), P("Beto", valor="2000.25")], MONTOS
    ), "1000.50 2000.25", []),
    # 100.000/7 = 14.285,714...: sobran 3 centavos.
    ("regalo entre siete", _cuenta([P(n) for n in "ABCDEFG"], total="100000"),
     "14285.72 14285.72 14285.72 14285.71 14285.71 14285.71 14285.71", None),
    ("cancha de fútbol entre diez", _cuenta(
        [P("J0", "45000"), *(P(f"J{i}") for i in range(1, 10))]
    ), " ".join(["4500"] * 10), [(f"J{i}", "J0", "4500") for i in range(1, 10)]),
    ("cada uno pagó justo lo suyo", _cuenta([P("Ana", "5000"), P("Beto", "5000")]),
     "5000 5000", []),
    ("postre a medias y lo demás propio", _cuenta(
        [P("Ana"), P("Beto"), P("Caro")], ITEMS,
        consumos=[C("8000", "Ana"), C("9000", "Beto"), C("7000", "Caro"),
                  C("5000", "Ana", "Caro")],
    ), "10500 9000 9500", []),
    ("los nombres sin tilde ni mayúsculas valen igual", _cuenta(
        [P("Ángela"), P("José  Luis")], ITEMS,
        consumos=[C("300", "angela"), C("700", "JOSE LUIS", "jose luis")],
    ), "300 700", []),
    ("la cuenta sin propina más el 10%", _cuenta(
        [P("Ana", "55000"), P("Beto")], cuenta="50000", propina_porcentaje="10"
    ), "27500 27500", [("Beto", "Ana", "27500")]),
    ("solo un envío", _cuenta([P("Ana"), P("Beto")], total="2000", extras=[E(ENVIO, "2000")]),
     "1000 1000", []),
    ("un centavo entre dos", _cuenta([P("Ana"), P("Beto")], total="0.01"), "0.01 0", []),
    ("dos centavos entre tres", _cuenta([P("Ana"), P("Beto"), P("Caro")], total="0.02"),
     "0.01 0.01 0", []),
    ("el monto más grande", _cuenta(
        [P("Ana"), P("Beto"), P("Caro")], total="999999999999.99"
    ), "333333333333.33 333333333333.33 333333333333.33", []),
]


@pytest.mark.parametrize(
    "cuenta, partes, pases", [c[1:] for c in CASOS], ids=[c[0] for c in CASOS]
)
def test_cr1_casos_reales(cuenta, partes, pases):
    """CR1: cada caso con sus partes y sus pases exactos; suma el total y los saldos, cero."""
    res = dividir_cuenta(cuenta)
    esperadas = [D(p) for p in partes.split()]
    assert [p.parte for p in res.partes] == esperadas
    assert sum(esperadas) == res.total
    assert sum(p.saldo for p in res.partes) == 0
    if pases is not None:
        assert [(p.de, p.a, p.monto) for p in res.pases] == [(d, a, D(m)) for d, a, m in pases]


def test_cr2_total_propina_y_diferencia():
    """CR2: el total sale de lo que se sabe y la propina se informa aparte."""
    def _tres(cuenta):
        res = dividir_cuenta(cuenta)
        return res.total, res.propina, res.diferencia

    dos = [P("Ana"), P("Beto")]
    # 55.000 pagados con el 10% adentro: 50.000 + 5.000.
    assert _tres(_cuenta(dos, total="55000", propina_porcentaje="10")) == (
        D("55000.00"), D("5000.00"), D("0.00")
    )
    # Cubierto de 3.000: (58.000 − 3.000)/1,1 = 50.000.
    assert _tres(_cuenta(
        dos, total="58000", propina_porcentaje="10", extras=[E(CUBIERTO, "3000")]
    )) == (D("58000.00"), D("5000.00"), D("0.00"))
    consumos = [C("20000", "Ana"), C("30000", "Beto")]
    assert _tres(_cuenta(dos, ITEMS, consumos=consumos, propina_porcentaje="10")) == (
        D("55000.00"), D("5000.00"), D("0.00")
    )
    puso = [P("Ana", "40000"), P("Beto")]
    assert _tres(_cuenta(puso, ITEMS, consumos=consumos)) == (
        D("40000.00"), D("0.00"), D("-10000.00")
    )


@pytest.mark.parametrize("cuenta, texto", [
    (_cuenta([P("Ana", "10")]), errores.FALTAN_PERSONAS),
    (_cuenta([P("Ana", "10"), P("  ")]), errores.FALTA_NOMBRE),
    (_cuenta([P("José", "10"), P("jose ")]), errores.PERSONA_REPETIDA),
    (_cuenta([P("Ana", "-10"), P("Beto")]), errores.MONTO_NEGATIVO),
    (_cuenta([P("Ana"), P("Beto")]), errores.FALTA_TOTAL),
    (_cuenta([P("Ana"), P("Beto")], ITEMS), errores.FALTA_TOTAL),
    (_cuenta([P("Ana"), P("Beto")], ITEMS, total="10"), errores.FALTAN_CONSUMOS),
    (_cuenta([P("Ana"), P("Beto")], total="0"), errores.TOTAL_CERO),
    (_cuenta([P("Ana", "50"), P("Beto", "40")], total="100"), errores.PAGOS_NO_SUMAN),
    (_cuenta([P("Ana", "50"), P("Beto")], cuenta="50", propina_porcentaje="10"),
     errores.PAGOS_NO_SUMAN),
    (_cuenta([P("Ana"), P("Beto")], total="100", extras=[E(ENVIO, "101")]),
     errores.EXTRAS_DE_MAS),
    (_cuenta([P("Ana"), P("Beto")], ITEMS, consumos=[C("10", "Zoe")]), errores.PERSONA_NO_ESTA),
    (_cuenta([P("Ana", no_paga=True), P("Beto", no_paga=True)], total="10"), errores.NADIE_PAGA),
])
def test_cr3_lo_que_no_se_puede_dividir(cuenta, texto):
    """CR3: cada error frena con su texto."""
    with pytest.raises(ErrorDivision) as e:
        dividir_cuenta(cuenta)
    assert e.value.mensaje == texto
