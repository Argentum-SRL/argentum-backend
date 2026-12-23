"""
7.14 D0 — Motor del reparto (app/services/division/calculo.py): redondeo por restos mayores,
turno de los centavos, topes y errores de cada modo. Los casos de la vida real están en
test_division_casos_reales.py y las propiedades, en test_division_propiedades.py.
"""
from __future__ import annotations

from decimal import Decimal as D
from fractions import Fraction

import pytest

from app.core.division import FormaExtra, ModoReparto
from app.services.division import errores
from app.services.division.calculo import Consumo, Extra, Persona, redondear, repartir
from app.services.division.errores import ErrorDivision

ABC = [Persona("a"), Persona("b"), Persona("c")]


def _partes(*args, **kw) -> list[D]:
    return list(repartir(*args, **kw).partes.values())


def test_mo1_los_centavos_que_sobran_rotan_con_el_turno():
    """MO1: 100 entre 3: el centavo de más le toca a uno distinto en cada turno."""
    assert _partes(D("100"), ABC) == [D("33.34"), D("33.33"), D("33.33")]
    assert _partes(D("100"), ABC, turno=1) == [D("33.33"), D("33.34"), D("33.33")]
    assert _partes(D("100"), ABC, turno=2) == [D("33.33"), D("33.33"), D("33.34")]
    assert _partes(D("100"), ABC, turno=3) == _partes(D("100"), ABC)
    en_tres = [sum(p) for p in zip(*(_partes(D("100"), ABC, turno=t) for t in range(3)))]
    assert en_tres == [D("100.00")] * 3


def test_mo2_el_centavo_va_al_resto_mas_grande_no_al_primero():
    """MO2: 10 en 1 y 5 partes: 1,666... y 8,333...: el centavo es del resto más grande."""
    personas = [Persona("b", D("5")), Persona("a", D("1"))]
    assert _partes(D("10"), personas) == [D("8.33"), D("1.67")]


def test_mo3_redondear_sirve_para_saldos_negativos():
    """MO3: partes exactas con signo que suman cero siguen sumando cero."""
    exactas = {"a": Fraction(-200, 3), "b": Fraction(-200, 3), "c": Fraction(400, 3)}
    centavos = redondear(exactas)
    assert sum(centavos.values()) == 0
    assert centavos == {"a": -66, "b": -67, "c": 133}
    with pytest.raises(ValueError):
        redondear({"a": Fraction(1, 3)})


def test_mo4_a_quien_le_toca_cero_le_queda_cero():
    """MO4: ni un centavo para quien no participa o está invitado."""
    personas = [Persona("a", no_paga=True), Persona("b"), Persona("c"), Persona("d")]
    assert _partes(D("100"), personas) == [D("0.00"), D("33.34"), D("33.33"), D("33.33")]
    sin_c = _partes(
        D("0.05"), ABC, ModoReparto.PARTES, {"a": D("1"), "b": D("1"), "c": D("0")}
    )
    assert sin_c == [D("0.03"), D("0.02"), D("0.00")]


def test_mo5_extra_segun_consumo_y_por_igual():
    """MO5: el mismo extra por igual o según lo que le tocó a cada uno."""
    consumos = [Consumo(D("1000"), {"a": D(1)}), Consumo(D("3000"), {"b": D(1)})]
    personas = ABC[:2]
    segun = _partes(
        D("4400"), personas, ModoReparto.ITEMS, consumos=consumos,
        extras=[Extra(D("400"), FormaExtra.PROPORCIONAL)],
    )
    igual = _partes(
        D("4400"), personas, ModoReparto.ITEMS, consumos=consumos,
        extras=[Extra(D("400"), FormaExtra.IGUALES)],
    )
    assert segun == [D("1100.00"), D("3300.00")]
    assert igual == [D("1200.00"), D("3200.00")]


def test_mo6_la_diferencia_de_los_consumos_se_informa():
    """MO6: lo que no suman los consumos se reparte según lo consumido y se avisa cuánto fue."""
    consumos = [Consumo(D("1000"), {"a": D(1)}), Consumo(D("3000"), {"b": D(1)})]
    de_mas = repartir(D("5000"), ABC[:2], ModoReparto.ITEMS, consumos=consumos)
    assert (list(de_mas.partes.values()), de_mas.diferencia) == (
        [D("1250.00"), D("3750.00")], D("1000.00")
    )
    de_menos = repartir(D("3000"), ABC[:2], ModoReparto.ITEMS, consumos=consumos)
    assert (list(de_menos.partes.values()), de_menos.diferencia) == (
        [D("750.00"), D("2250.00")], D("-1000.00")
    )


UNO = {"a": D(1)}


@pytest.mark.parametrize("datos, texto", [
    (dict(total=D(0)), errores.TOTAL_CERO),
    (dict(total=D(-5)), errores.TOTAL_CERO),
    (dict(personas=[]), errores.FALTAN_PERSONAS),
    (dict(personas=[Persona("a"), Persona("a")]), errores.PERSONA_REPETIDA),
    (dict(personas=[Persona("a", D(0)), Persona("b")]), errores.MONTO_NEGATIVO),
    (dict(personas=[Persona("a", no_paga=True)]), errores.NADIE_PAGA),
    (dict(extras=[Extra(D(-1), FormaExtra.IGUALES)]), errores.MONTO_NEGATIVO),
    (dict(extras=[Extra(D("100.01"), FormaExtra.IGUALES)]), errores.EXTRAS_DE_MAS),
    (dict(valores={"a": D(101)}), errores.AJUSTES_DE_MAS),
    (dict(valores={"a": D(-90)}), errores.AJUSTES_DE_MAS),
    (dict(modo=ModoReparto.PARTES, valores={"a": D(-1)}), errores.MONTO_NEGATIVO),
    (dict(modo=ModoReparto.PARTES, valores=dict.fromkeys("abc", D(0))), errores.PARTES_CERO),
    (dict(modo=ModoReparto.PORCENTAJE, valores={"a": D(50), "b": D(49)}),
     errores.PORCENTAJE_NO_SUMA),
    (dict(modo=ModoReparto.PORCENTAJE, valores={"a": D(110), "b": D(-10)}),
     errores.MONTO_NEGATIVO),
    (dict(modo=ModoReparto.MONTOS, valores={"a": D(60), "b": D(30), "c": D(9)}),
     errores.MONTOS_NO_SUMAN),
    (dict(modo=ModoReparto.MONTOS, valores={"a": D(60), "b": D(41)}), errores.MONTOS_NO_SUMAN),
    (dict(modo=ModoReparto.MONTOS, valores={"a": D(-1)}), errores.MONTO_NEGATIVO),
    (dict(modo=ModoReparto.ITEMS), errores.FALTAN_CONSUMOS),
    (dict(modo=ModoReparto.ITEMS, consumos=[Consumo(D(0), UNO)]), errores.MONTO_NEGATIVO),
    (dict(modo=ModoReparto.ITEMS, consumos=[Consumo(D(1), {"z": D(1)})]),
     errores.PERSONA_NO_ESTA),
    (dict(modo=ModoReparto.ITEMS, consumos=[Consumo(D(1), {"a": D(0)})]),
     errores.MONTO_NEGATIVO),
])
def test_mo7_cada_error_con_su_texto(datos, texto):
    """MO7: lo que no se puede dividir frena con un texto claro."""
    with pytest.raises(ErrorDivision) as e:
        repartir(**{"total": D(100), "personas": ABC, **datos})
    assert (e.value.mensaje, e.value.codigo) == (texto, 400)


def test_mo8_tolerancia_del_porcentaje():
    """MO8: 33,3 tres veces (99,9) y 14,3 siete veces (100,1) valen como 100; 99,8 no."""
    tercios = dict.fromkeys("abc", D("33.3"))
    assert _partes(D("90"), ABC, ModoReparto.PORCENTAJE, tercios) == [D("30.00")] * 3
    siete = [Persona(i) for i in range(7)]
    septimos = dict.fromkeys(range(7), D("14.3"))
    assert _partes(D("70"), siete, ModoReparto.PORCENTAJE, septimos) == [D("10.00")] * 7
    with pytest.raises(ErrorDivision):
        repartir(D("90"), ABC, ModoReparto.PORCENTAJE, {**tercios, "a": D("33.2")})
