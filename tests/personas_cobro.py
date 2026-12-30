"""Personas sintéticas que cobran de distintas formas. Cada una: lista de (fecha, monto, subcategoría)."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal
import random
from typing import Callable

FERIADOS: list[date] = [
    date(2025, 11, 21),
    date(2025, 11, 24),
    date(2025, 12, 8),
    date(2025, 12, 25),
    date(2026, 1, 1),
    date(2026, 2, 16),
    date(2026, 2, 17),
    date(2026, 3, 23),
    date(2026, 3, 24),
    date(2026, 4, 2),
    date(2026, 4, 3),
    date(2026, 5, 1),
    date(2026, 5, 25),
    date(2026, 6, 15),
    date(2026, 6, 20),
    date(2026, 7, 9),
    date(2026, 7, 10),
    date(2026, 8, 17),
    date(2026, 10, 12),
    date(2026, 11, 23),
    date(2026, 12, 7),
    date(2026, 12, 8),
    date(2026, 12, 25),
    date(2027, 1, 1),
    date(2027, 2, 8),
    date(2027, 2, 9),
]

MESES: list[tuple[int, int]] = [(2025, 11), (2025, 12)] + [(2026, mes) for mes in range(1, 13)]
MILES = Decimal(1000)


def habil(fecha: date) -> bool:
    """Devuelve True si la fecha es día hábil bancario en Argentina."""
    return fecha.weekday() < 5 and fecha not in FERIADOS


def antes(fecha: date) -> date:
    """Corre la fecha hacia atrás hasta el primer día hábil."""
    actual = fecha
    while not habil(actual):
        actual -= timedelta(days=1)
    return actual


def despues(fecha: date) -> date:
    """Corre la fecha hacia adelante hasta el primer día hábil."""
    actual = fecha
    while not habil(actual):
        actual += timedelta(days=1)
    return actual


def nhabil(anio: int, mes: int, numero: int) -> date:
    """Devuelve el N-ésimo día hábil de un mes."""
    actual = date(anio, mes, 1)
    contados = 0
    while True:
        if habil(actual):
            contados += 1
            if contados == numero:
                return actual
        actual += timedelta(days=1)


def uhabil(anio: int, mes: int) -> date:
    """Devuelve el último día hábil de un mes."""
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    return antes(date(anio, mes, ultimo_dia))


def r(miles: int | float) -> Decimal:
    """Convierte un monto expresado en miles a Decimal en pesos."""
    return Decimal(int(miles)) * MILES


def _mensual(
    fn_fecha: Callable[[int, int], date],
    fn_monto: Callable[[int], int | float] = lambda indice: 1000,
    subcategoria: str = "Sueldo",
) -> list[tuple[date, Decimal, str]]:
    """Genera un cobro mensual para cada par (año, mes) de MESES."""
    return [
        (fn_fecha(anio, mes), r(fn_monto(indice)), subcategoria)
        for indice, (anio, mes) in enumerate(MESES)
    ]


def P() -> dict[str, tuple[str, str, list[tuple[date, Decimal, str]]]]:
    """Primera tanda de 22 personas sintéticas."""
    personas: dict[str, tuple[str, str, list[tuple[date, Decimal, str]]]] = {}

    personas["01 Blanco, último día hábil"] = (
        "regla",
        "ultimo_dia_habil",
        _mensual(uhabil),
    )
    personas["02 Blanco, primer día hábil"] = (
        "regla",
        "primer_dia_habil",
        _mensual(lambda anio, mes: nhabil(anio, mes, 1)),
    )
    personas["03 Blanco, 4.º día hábil"] = (
        "regla",
        "dia_habil_4",
        _mensual(lambda anio, mes: nhabil(anio, mes, 4)),
    )

    dias_en_negro = [4, 7, 4, 1, 7, 2, 7, 4, 7, 10, 7, 4, 7, 9]
    personas["04 En negro, del 1 al 10 (mes desde el 1)"] = (
        "dia_fijo",
        "1",
        [
            (date(anio, mes, dias_en_negro[indice]), r(700), "Sueldo")
            for indice, (anio, mes) in enumerate(MESES)
        ],
    )
    personas["05 En negro, del 1 al 10 (mes desde el 5)"] = (
        "dia_fijo",
        "5",
        [
            (date(anio, mes, dias_en_negro[indice]), r(700), "Sueldo")
            for indice, (anio, mes) in enumerate(MESES)
        ],
    )

    cobros_quincena: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cobros_quincena.append((despues(date(anio, mes, 5)), r(500), "Sueldo"))
        cobros_quincena.append((antes(date(anio, mes, 20)), r(500), "Sueldo"))
    personas["06 Quincena 5 y 20"] = ("dia_fijo", "5", cobros_quincena)

    rng_dos_partes = random.Random(6)
    cobros_dos_partes: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cobros_dos_partes.append((date(anio, mes, rng_dos_partes.randint(1, 5)), r(600), "Sueldo"))
        cobros_dos_partes.append((date(anio, mes, rng_dos_partes.randint(15, 20)), r(400), "Sueldo"))
    personas["07 Sueldo en dos partes (60/40, 2 semanas)"] = ("dia_fijo", "1", cobros_dos_partes)

    rng_horas_extra = random.Random(7)
    cobros_horas_extra: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cobros_horas_extra.append((nhabil(anio, mes, 1), r(900), "Sueldo"))
        dia_extra = rng_horas_extra.randint(20, 24)
        monto_extra = rng_horas_extra.randint(80, 300)
        cobros_horas_extra.append((date(anio, mes, dia_extra), r(monto_extra), "Bonos y extras"))
    personas["08 Sueldo + horas extra a las 3 semanas"] = (
        "regla",
        "primer_dia_habil",
        cobros_horas_extra,
    )

    rng_semanal = random.Random(8)
    cobros_semanal: list[tuple[date, Decimal, str]] = []
    fecha_actual = date(2025, 11, 7)
    while fecha_actual <= date(2026, 12, 31):
        cobros_semanal.append((fecha_actual, r(rng_semanal.randint(180, 240)), "Sueldo"))
        fecha_actual += timedelta(days=7)
    personas["09 Por semana, los viernes"] = ("dia_fijo", "1", cobros_semanal)

    rng_changas = random.Random(9)
    cobros_changas: list[tuple[date, Decimal, str]] = []
    fecha_actual = date(2025, 11, 3)
    while fecha_actual <= date(2026, 12, 31):
        if fecha_actual.weekday() < 6 and rng_changas.random() < 0.55:
            cobros_changas.append(
                (fecha_actual, r(rng_changas.randint(25, 80)), "Freelance y changas")
            )
        fecha_actual += timedelta(days=1)
    personas["10 Changas, por día"] = ("dia_fijo", "1", cobros_changas)

    rng_freelance = random.Random(10)
    cobros_freelance: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cantidad_clientes = rng_freelance.choice([0, 1, 2, 2, 3])
        for _ in range(cantidad_clientes):
            dia_cobro = rng_freelance.randint(1, 28)
            monto_cobro = rng_freelance.randint(200, 900)
            cobros_freelance.append((date(anio, mes, dia_cobro), r(monto_cobro), "Freelance y changas"))
    personas["11 Freelance, 1 a 3 clientes sin fecha"] = ("dia_fijo", "1", cobros_freelance)

    cobros_dos_trabajos_10: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cobros_dos_trabajos_10.append((nhabil(anio, mes, 1), r(800), "Sueldo"))
        cobros_dos_trabajos_10.append((despues(date(anio, mes, 10)), r(500), "Sueldo"))
    personas["12 Dos trabajos (1.º hábil 800 y día 10, 500)"] = (
        "regla",
        "primer_dia_habil",
        cobros_dos_trabajos_10,
    )

    cobros_dos_trabajos_15: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cobros_dos_trabajos_15.append((nhabil(anio, mes, 1), r(800), "Sueldo"))
        cobros_dos_trabajos_15.append((despues(date(anio, mes, 15)), r(300), "Sueldo"))
    personas["13 Dos trabajos (800 y 300)"] = (
        "regla",
        "primer_dia_habil",
        cobros_dos_trabajos_15,
    )

    rng_propinas = random.Random(12)
    cobros_propinas: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cobros_propinas.append((nhabil(anio, mes, 2), r(500), "Sueldo"))
        for dia_propina in (7, 14, 21, 28):
            cobros_propinas.append(
                (date(anio, mes, dia_propina), r(rng_propinas.randint(40, 130)), "Bonos y extras")
            )
    personas["14 Sueldo + propinas por semana"] = ("regla", "dia_habil_2", cobros_propinas)

    rng_vendedor = random.Random(13)
    personas["15 Vendedor, básico + comisión en un pago"] = (
        "regla",
        "dia_habil_4",
        _mensual(
            lambda anio, mes: nhabil(anio, mes, 4),
            lambda indice: 600 + rng_vendedor.randint(0, 700),
        ),
    )

    dias_jubilacion = [11, 11, 12, 11, 11, 13, 11, 11, 13, 11, 11, 13, 11, 11]
    personas["16 Jubilación mínima, fecha de ANSES"] = (
        "dia_fijo",
        "11",
        [
            (despues(date(anio, mes, dias_jubilacion[indice])), r(460), "Jubilación o pensión")
            for indice, (anio, mes) in enumerate(MESES)
        ],
    )

    personas["17 Aumento de 35% en septiembre"] = (
        "regla",
        "primer_dia_habil",
        _mensual(
            lambda anio, mes: nhabil(anio, mes, 1),
            lambda indice: 1000 if indice < 10 else 1350,
        ),
    )

    atrasos = [0, 0, 3, 0, 1, 0, 0, 5, 2, 0, 4, 8, 3, 6]
    personas["18 En blanco que se atrasa (hasta 8 días)"] = (
        "regla",
        "dia_habil_4",
        [
            (despues(nhabil(anio, mes, 4) + timedelta(days=atrasos[indice])), r(1000), "Sueldo")
            for indice, (anio, mes) in enumerate(MESES)
        ],
    )

    personas["19 Cobra el 5, si cae finde se adelanta"] = (
        "dia_fijo",
        "5",
        _mensual(lambda anio, mes: antes(date(anio, mes, 5))),
    )

    cobros_cambio_trabajo = [
        item
        for item in _mensual(lambda anio, mes: nhabil(anio, mes, 1))
        if item[0] < date(2026, 9, 1)
    ] + [
        (date(2026, 11, 10), r(1200), "Sueldo"),
        (date(2026, 12, 10), r(1200), "Sueldo"),
    ]
    personas["20 Cambió de trabajo (2 meses sin sueldo)"] = (
        "regla",
        "primer_dia_habil",
        cobros_cambio_trabajo,
    )

    rng_familia = random.Random(20)
    cobros_familia: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cantidad_ayudas = rng_familia.choice([1, 1, 2])
        for _ in range(cantidad_ayudas):
            dia_ayuda = rng_familia.randint(1, 28)
            monto_ayuda = rng_familia.randint(80, 250)
            cobros_familia.append((date(anio, mes, dia_ayuda), r(monto_ayuda), "Ayuda familiar"))
    personas["21 La familia le pasa plata, sin fecha ni monto"] = ("dia_fijo", "1", cobros_familia)

    personas["22 Sin ingresos anotados"] = ("dia_fijo", "1", [])

    return {
        clave: (tipo_ciclo, valor_ciclo, sorted(lista_cobros, key=lambda item: item[0]))
        for clave, (tipo_ciclo, valor_ciclo, lista_cobros) in personas.items()
    }
