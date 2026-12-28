"""
tests/test_cobros_aprendidos.py — Pruebas unitarias de cobros_aprendidos_service.

No depende de la base de datos: fija los feriados en memoria desde tests/personas_cobro.py
y los restaura al terminar cada prueba.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.services import dias_habiles_service
from app.services.cobros_aprendidos_service import (
    ReglaCobro,
    aprender_regla,
    fechas_de_regla,
    historia_util,
    lo_que_suele_cobrar,
    separar_por_fecha,
    techo_de_fuente,
)
from tests.personas_cobro import FERIADOS, despues, uhabil


@pytest.fixture(autouse=True)
def feriados_fijos():
    """Carga los feriados fijos de prueba en _feriados_cache y restaura el estado previo."""
    cache_anterior = {
        anio: list(fechas)
        for anio, fechas in dias_habiles_service._feriados_cache.items()
    }
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2029):
        dias_habiles_service._feriados_cache[anio] = [
            fecha for fecha in FERIADOS if fecha.year == anio
        ]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_anterior)


def _miles(valores: list[int]) -> list[Decimal]:
    """Convierte enteros expresados en miles a Decimal en pesos."""
    return [Decimal(valor) * Decimal("1000") for valor in valores]


def test_ultimo_dia_habil_2026_enero_a_diciembre():
    fechas = [uhabil(2026, mes) for mes in range(1, 13)]
    regla = aprender_regla(fechas)

    assert regla == ReglaCobro(
        regla="ultimo_dia_habil",
        ajuste=None,
        antes=0,
        despues=0,
        cantidad=12,
    )
    assert fechas_de_regla(regla, date(2026, 1, 1), date(2026, 12, 31)) == fechas


def test_margen_contiene_todos_los_cobros_y_no_supera_9_dias():
    dias = [4, 7, 4, 1, 7, 2, 7, 4, 7, 10, 7, 4]
    fechas = [date(2026, mes, dia) for mes, dia in enumerate(dias, start=1)]

    util = historia_util(fechas)
    assert len(util) == 12

    regla = aprender_regla(util)
    assert regla is not None
    assert regla.cantidad == 12
    assert regla.despues - regla.antes <= 9

    fechas_regla = fechas_de_regla(regla, date(2025, 12, 1), date(2027, 1, 31))
    for fecha in fechas:
        cercana = min(fechas_regla, key=lambda candidata: abs((candidata - fecha).days))
        diferencia = (fecha - cercana).days
        assert regla.antes <= diferencia <= regla.despues


def test_cambio_de_regla_descarta_historia_vieja():
    cobros_dia_5 = [despues(date(2026, mes, 5)) for mes in range(1, 13)]
    cobros_ultimo_habil = [uhabil(2027, mes) for mes in (1, 2, 3)]
    fechas = cobros_dia_5 + cobros_ultimo_habil

    util = historia_util(fechas)
    regla = aprender_regla(util)

    assert len(util) == 3
    assert regla is not None
    assert regla.regla == "ultimo_dia_habil"
    assert regla.cantidad == 3
    assert regla.antes == 0
    assert regla.despues == 0


def test_historia_util_conserva_hasta_24_y_puede_reiniciar_mas_de_una_vez():
    fechas_30: list[date] = []
    anio, mes = 2024, 7
    for _ in range(30):
        fechas_30.append(date(anio, mes, 5))
        if mes == 12:
            anio += 1
            mes = 1
        else:
            mes += 1

    util_30 = historia_util(fechas_30)
    assert len(util_30) == 24
    assert util_30 == fechas_30[-24:]

    tramo_1 = [date(2025, mes_idx, 5) for mes_idx in range(1, 7)]
    tramo_2 = [date(2025, mes_idx, 15) for mes_idx in range(7, 13)]
    tramo_3 = [date(2026, mes_idx, 25) for mes_idx in range(1, 4)]
    util_doble_cambio = historia_util(tramo_1 + tramo_2 + tramo_3)

    assert util_doble_cambio == tramo_3


def test_dia_31_en_meses_de_28_y_30_no_inventa_ni_salta():
    regla_31 = ReglaCobro(regla="31", ajuste=None, antes=0, despues=0, cantidad=12)
    fechas = fechas_de_regla(regla_31, date(2026, 1, 1), date(2026, 12, 31))

    assert len(fechas) == 12
    assert [fecha.month for fecha in fechas] == list(range(1, 13))
    assert fechas[1] == date(2026, 2, 28)
    assert fechas[3] == date(2026, 4, 30)

    cobros = [
        (date(2026, 1, 31), Decimal("1000")),
        (date(2026, 2, 28), Decimal("1000")),
        (date(2026, 3, 31), Decimal("1000")),
    ]
    assert techo_de_fuente(cobros, date(2026, 4, 10), date(2026, 4, 30)) == Decimal("1000.00")

    cobros_con_abril = cobros + [(date(2026, 4, 30), Decimal("1000"))]
    assert techo_de_fuente(cobros_con_abril, date(2026, 4, 30), date(2026, 5, 15)) == Decimal(
        "0.00"
    )


def test_cambio_de_feriados_recalcula_la_regla():
    regla_ultimo = ReglaCobro(
        regla="ultimo_dia_habil",
        ajuste=None,
        antes=0,
        despues=0,
        cantidad=12,
    )
    antes_del_cambio = fechas_de_regla(regla_ultimo, date(2026, 7, 1), date(2026, 7, 31))
    assert antes_del_cambio == [date(2026, 7, 31)]

    dias_habiles_service._feriados_cache[2026] = list(
        dias_habiles_service._feriados_cache[2026]
    ) + [date(2026, 7, 31)]

    despues_del_cambio = fechas_de_regla(regla_ultimo, date(2026, 7, 1), date(2026, 7, 31))
    assert despues_del_cambio == [date(2026, 7, 30)]


def test_separar_por_fecha_dos_turnos_300_el_5_y_400_el_12():
    cobros: list[tuple[date, Decimal]] = []
    for mes in range(1, 7):
        cobros.append((date(2026, mes, 5), Decimal("300")))
        cobros.append((date(2026, mes, 12), Decimal("400")))

    grupos = separar_por_fecha(cobros)

    assert len(grupos) == 2
    assert len(grupos[0]) == 6
    assert len(grupos[1]) == 6
    assert all(fecha.day == 5 and monto == Decimal("300") for fecha, monto in grupos[0])
    assert all(fecha.day == 12 and monto == Decimal("400") for fecha, monto in grupos[1])


def test_separar_por_fecha_devuelve_vacio_con_pocos_o_cuatro_por_mes():
    assert separar_por_fecha([]) == []
    assert separar_por_fecha([(date(2026, 1, 5), Decimal("100"))]) == []

    semanales = [
        (date(2026, 1, 2) + timedelta(days=7 * indice), Decimal("200"))
        for indice in range(20)
    ]
    assert separar_por_fecha(semanales) == []


@pytest.mark.parametrize(
    ("serie_miles", "esperado"),
    [
        ([1000] * 8 + [1350] * 4, (Decimal("1350000.00"), "parejo")),
        ([1000] * 9 + [100, 1000, 1000], (Decimal("1000000.00"), "parejo")),
        ([1000] * 9 + [10000, 1000, 1000], (Decimal("1000000.00"), "parejo")),
        ([1000] * 9 + [1600, 1000, 1000], (Decimal("1000000.00"), "parejo")),
        ([830, 1256, 791, 733, 672, 1144], (Decimal("732000.00"), "variable")),
        ([1850, 1999, 2158, 2331, 2518, 2719], (Decimal("2719000.00"), "parejo")),
    ],
)
def test_lo_que_suele_cobrar_casos_principales(serie_miles, esperado):
    assert lo_que_suele_cobrar(_miles(serie_miles)) == esperado


def test_lo_que_suele_cobrar_vacio_y_pocos_meses():
    assert lo_que_suele_cobrar([]) is None
    assert lo_que_suele_cobrar(_miles([1000])) == (Decimal("1000000.00"), "variable")
    assert lo_que_suele_cobrar(_miles([1000, 1200])) == (Decimal("1000000.00"), "variable")


def test_techo_mensual_fijo_por_delante_y_ya_cobrado():
    cobros = [(date(2026, mes, 5), Decimal("1000")) for mes in range(1, 7)]

    assert techo_de_fuente(cobros, date(2026, 7, 1), date(2026, 7, 31)) == Decimal("1000.00")

    cobros_julio = cobros + [(date(2026, 7, 5), Decimal("1000"))]
    assert techo_de_fuente(cobros_julio, date(2026, 7, 6), date(2026, 7, 31)) == Decimal("0.00")
    assert techo_de_fuente(cobros, date(2026, 7, 10), date(2026, 7, 10)) == Decimal("0.00")


def test_techo_por_bloques_prorratea_los_dias():
    # Tres bloques enteros de 30 días hacia atrás desde el 1/7/2026: 300, 450 y 380.
    hoy = date(2026, 7, 1)
    hasta = date(2026, 7, 21)
    cobros: list[tuple[date, Decimal]] = [(date(2026, 3, 20), Decimal("50"))]
    for dia in (5, 11, 17, 23, 29):
        cobros.append((date(2026, 4, dia), Decimal("60")))
        cobros.append((date(2026, 5, dia), Decimal("90")))
        cobros.append((date(2026, 6, dia), Decimal("76")))

    assert techo_de_fuente(cobros, hoy, hasta) == Decimal("300.00")


def test_techo_con_quincena():
    cobros: list[tuple[date, Decimal]] = []
    for mes in range(1, 7):
        cobros.append((date(2026, mes, 5), Decimal("500")))
        cobros.append((date(2026, mes, 20), Decimal("500")))

    assert techo_de_fuente(cobros, date(2026, 7, 1), date(2026, 7, 31)) == Decimal("1000.00")

    cobros_primera = cobros + [(date(2026, 7, 5), Decimal("500"))]
    assert techo_de_fuente(cobros_primera, date(2026, 7, 6), date(2026, 7, 31)) == Decimal(
        "500.00"
    )

    cobros_ambas = cobros_primera + [(date(2026, 7, 20), Decimal("500"))]
    assert techo_de_fuente(cobros_ambas, date(2026, 7, 21), date(2026, 7, 31)) == Decimal("0.00")


def test_techo_con_cobro_semanal_y_caida_a_bloques_si_vencio():
    montos = [
        Decimal("190"),
        Decimal("195"),
        Decimal("210"),
        Decimal("200"),
        Decimal("185"),
        Decimal("180"),
        Decimal("220"),
        Decimal("200"),
    ]
    cobros = [
        (date(2026, 5, 15) + timedelta(days=7 * indice), monto)
        for indice, monto in enumerate(montos)
    ]

    # Último cobro: 3/7/2026; faltan 4 viernes (10, 17, 24 y 31/7); mayor de los últimos 3 = 220.
    assert techo_de_fuente(cobros, date(2026, 7, 3), date(2026, 7, 31)) == Decimal("880.00")

    # Con 17 días sin cobrar (> 7 + 7), deja de ser semanal y cae a bloques de 30 días.
    # Bloque (21/5..20/6]: 195 + 210 + 200 + 185 + 180 = 970 -> 970 * 10 / 30 = 323.33.
    techo_bloques = techo_de_fuente(cobros, date(2026, 7, 20), date(2026, 7, 30))
    assert techo_bloques == Decimal("323.33")


def test_techo_con_ultimo_cobro_de_mas_de_50_dias():
    cobros = [(date(2026, mes, 5), Decimal("1000")) for mes in range(1, 6)]
    assert techo_de_fuente(cobros, date(2026, 7, 1), date(2026, 7, 31)) == Decimal("0.00")


def test_techo_con_turno_atrasado():
    cobros = [(date(2026, mes, 5), Decimal("1000")) for mes in range(1, 7)]

    # 4 días de atraso (dentro de despues + 7): todavía suma.
    assert techo_de_fuente(cobros, date(2026, 7, 9), date(2026, 7, 31)) == Decimal("1000.00")

    # 10 días de atraso (pasó despues + 7): ya no se espera.
    assert techo_de_fuente(cobros, date(2026, 7, 15), date(2026, 7, 31)) == Decimal("0.00")


def test_relaciones_duplicar_montos_orden_y_no_negativo():
    cobros_mensuales = [(date(2026, mes, 5), Decimal("1000")) for mes in range(1, 7)]
    cobros_dobles = [(fecha, monto * Decimal("2")) for fecha, monto in cobros_mensuales]

    techo_base = techo_de_fuente(cobros_mensuales, date(2026, 7, 1), date(2026, 7, 31))
    techo_doble = techo_de_fuente(cobros_dobles, date(2026, 7, 1), date(2026, 7, 31))
    assert techo_doble == techo_base * Decimal("2")

    cobros_desordenados = list(reversed(cobros_mensuales))
    assert techo_de_fuente(cobros_desordenados, date(2026, 7, 1), date(2026, 7, 31)) == techo_base
    assert aprender_regla([fecha for fecha, _ in cobros_desordenados]) == aprender_regla(
        [fecha for fecha, _ in cobros_mensuales]
    )
    assert historia_util([fecha for fecha, _ in cobros_desordenados]) == historia_util(
        [fecha for fecha, _ in cobros_mensuales]
    )
    assert separar_por_fecha(cobros_desordenados) == separar_por_fecha(cobros_mensuales)

    # Un solo cobro va por bloques y nunca da negativo.
    techo_unico = techo_de_fuente([(date(2026, 6, 20), Decimal("600"))], date(2026, 7, 1), date(2026, 7, 16))
    assert techo_unico == Decimal("300.00")
    assert techo_de_fuente([], date(2026, 7, 1), date(2026, 7, 31)) >= Decimal("0.00")
    assert techo_de_fuente(
        [(date(2026, 6, 25), Decimal("-500"))], date(2026, 7, 1), date(2026, 7, 31)
    ) >= Decimal("0.00")
