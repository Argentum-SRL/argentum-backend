"""
7.14 D0 — Saldos y pases (app/services/division/pases.py): grupos de varios gastos, pases ya
hechos, dos monedas, menor cantidad de pases y grupos grandes.
"""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from app.services.division.calculo import Persona, repartir
from app.services.division.pases import GastoHecho, Pase, juntar_en_pesos, pases_minimos, saldos


def _gasto(quien: str, total: str, personas: str) -> GastoHecho:
    partes = repartir(D(total), [Persona(p) for p in personas]).partes
    return GastoHecho({quien: D(total)}, partes)


def _tuplas(pases) -> list[tuple]:
    return [(p.de, p.a, p.monto) for p in pases]


def test_pa1_viaje_de_varios_dias():
    """PA1: cabaña 90.000 (A) y nafta 30.000 (B) entre 3; asado 20.000 (C) entre B y C."""
    gastos = [_gasto("a", "90000", "abc"), _gasto("b", "30000", "abc"), _gasto("c", "20000", "bc")]
    netos = saldos("abc", gastos)
    assert netos == {"a": D("50000.00"), "b": D("-20000.00"), "c": D("-30000.00")}
    assert _tuplas(pases_minimos(netos)) == [
        ("c", "a", D("30000.00")), ("b", "a", D("20000.00"))
    ]


def test_pa2_un_pase_ya_hecho_baja_lo_que_falta():
    """PA2: C ya le pasó 10.000 a A; si pasa de más, A le tiene que devolver."""
    gastos = [_gasto("a", "60000", "abc")]
    con_pase = saldos("abc", gastos, [Pase("c", "a", D("10000"))])
    assert con_pase == {"a": D("30000.00"), "b": D("-20000.00"), "c": D("-10000.00")}
    de_mas = saldos("ab", [_gasto("a", "100", "ab")], [Pase("b", "a", D("70"))])
    assert _tuplas(pases_minimos(de_mas)) == [("a", "b", D("20.00"))]


def test_pa3_cadena_que_se_corta():
    """PA3: A le tiene que pasar 100 a B y B 100 a C: alcanza con que A le pase a C."""
    netos = {"a": D("-100"), "b": D("0"), "c": D("100")}
    assert _tuplas(pases_minimos(netos)) == [("a", "c", D("100.00"))]


def test_pa4_busca_los_subgrupos_que_se_compensan():
    """
    PA4: 10 = 6 + 4 y 9 = 8 + 1 son dos subgrupos que se compensan solos: alcanza con 4 pases.
    Yendo siempre del saldo más grande al más chico harían falta 5.
    """
    netos = {"a": D(10), "b": D(9), "c": D(-6), "d": D(-4), "e": D(-8), "f": D(-1)}
    assert _tuplas(pases_minimos(netos)) == [
        ("e", "b", D("8.00")), ("c", "a", D("6.00")), ("d", "a", D("4.00")), ("f", "b", D("1.00"))
    ]


def test_pa5_todos_en_cero_no_hay_pases():
    """PA5: sin saldos, sin pases; y los que no suman cero son un error del programa."""
    assert pases_minimos({"a": D(0), "b": D("0.00")}) == []
    assert pases_minimos({}) == []
    with pytest.raises(ValueError):
        pases_minimos({"a": D(1), "b": D("-0.99")})


def test_pa6_grupo_grande():
    """PA6: 30 personas: primero los que se compensan de a dos y nunca más de n − 1 pases."""
    netos = {i: D(i + 1) for i in range(15)}
    netos |= {15 + i: D(-(i + 1)) for i in range(15)}
    pases = pases_minimos(netos)
    assert len(pases) == 15
    assert _tuplas(pases)[0] == (29, 14, D("15.00"))
    uno_puso_todo = {0: D("29.00"), **{i: D("-1.00") for i in range(1, 30)}}
    assert len(pases_minimos(uno_puso_todo)) == 29


def test_pa7_dos_monedas_juntas_en_pesos():
    """PA7: 100 dólares a 1.450,50 y los pesos: todo en pesos y sin perder un centavo."""
    pesos = {"a": D("-30000"), "b": D("30000")}
    dolares = {"a": D("66.67"), "b": D("-33.34"), "c": D("-33.33")}
    juntos = juntar_en_pesos(pesos, dolares, D("1450.505"))
    assert sum(juntos.values()) == 0
    # A: 66,67 × 1450,505 = 96705,16835. B: −48359,8367. C: −48345,33165.
    assert juntos == {"a": D("66705.17"), "b": D("-18359.84"), "c": D("-48345.33")}
