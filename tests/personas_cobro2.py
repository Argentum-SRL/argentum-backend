"""Segunda tanda de personas sintéticas: ruido, olvidos y formas que no se usaron para ajustar el método."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random

from tests.personas_cobro import MESES, despues, nhabil, r, uhabil

TipoPersona = tuple[str, str, list[tuple[date, Decimal, str]]]


def P2() -> tuple[dict[str, TipoPersona], dict[str, TipoPersona]]:
    """Devuelve (anotadas, reales) para la segunda tanda de 12 personas."""
    anotadas: dict[str, TipoPersona] = {}
    reales: dict[str, TipoPersona] = {}

    def agregar(
        clave: str,
        tipo_ciclo: str,
        valor_ciclo: str,
        lista_cobros: list[tuple[date, Decimal, str]],
        olvido: float = 0.0,
        semilla: int = 1,
    ) -> None:
        rng_olvido = random.Random(semilla)
        ordenada = sorted(lista_cobros, key=lambda item: item[0])
        reales[clave] = (tipo_ciclo, valor_ciclo, ordenada)
        anotadas[clave] = (
            tipo_ciclo,
            valor_ciclo,
            [item for item in ordenada if rng_olvido.random() >= olvido],
        )

    generador = random.Random(101)

    agregar(
        "31 Último hábil, se olvida 1 de cada 6",
        "regla",
        "ultimo_dia_habil",
        [(uhabil(anio, mes), r(generador.randint(950, 1100)), "Sueldo") for anio, mes in MESES],
        0.17,
        5,
    )

    cobros_32: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        dia_cobro = generador.randint(5, 15)
        monto_cobro = generador.choice([600, 600, 650])
        cobros_32.append((date(anio, mes, dia_cobro), r(monto_cobro), "Sueldo"))
    agregar("32 Del 5 al 15, en negro", "dia_fijo", "5", cobros_32)

    cobros_33: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        if generador.random() < 0.6:
            cobros_33.append((date(anio, mes, generador.randint(1, 10)), r(700), "Sueldo"))
        else:
            cobros_33.append((date(anio, mes, generador.randint(1, 5)), r(400), "Sueldo"))
            cobros_33.append((date(anio, mes, generador.randint(8, 14)), r(300), "Sueldo"))
    agregar("33 Del 1 al 10 y a veces en dos veces", "dia_fijo", "1", cobros_33)

    cobros_34: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        fecha_primera = despues(date(anio, mes, 2) + timedelta(days=generador.randint(0, 3)))
        monto_primera = generador.randint(380, 520)
        cobros_34.append((fecha_primera, r(monto_primera), "Sueldo"))

        fecha_segunda = despues(date(anio, mes, 17) + timedelta(days=generador.randint(0, 3)))
        monto_segunda = generador.randint(380, 520)
        cobros_34.append((fecha_segunda, r(monto_segunda), "Sueldo"))
    agregar("34 Quincena con horas, 1 a 3 días tarde", "dia_fijo", "1", cobros_34)

    cobros_35: list[tuple[date, Decimal, str]] = []
    fecha_actual = date(2025, 11, 1)
    while fecha_actual <= date(2026, 12, 31):
        atraso = generador.choice([0, 0, 0, 1, 2])
        monto_semana = generador.randint(120, 260)
        cobros_35.append((fecha_actual + timedelta(days=atraso), r(monto_semana), "Sueldo"))
        fecha_actual += timedelta(days=7)
    agregar("35 Por semana, sábado o lunes, con olvidos", "dia_fijo", "1", cobros_35, 0.1, 7)

    cobros_36: list[tuple[date, Decimal, str]] = []
    fecha_actual = date(2025, 11, 6)
    while fecha_actual <= date(2026, 12, 31):
        cobros_36.append((fecha_actual, r(generador.randint(400, 440)), "Sueldo"))
        fecha_actual += timedelta(days=14)
    agregar("36 Cada 14 días", "dia_fijo", "1", cobros_36)

    cobros_37: list[tuple[date, Decimal, str]] = [
        (date(anio, mes, 20), r(850), "Sueldo") for anio, mes in MESES
    ]
    for anio, mes in MESES:
        cantidad_changas = generador.randint(0, 4)
        for _ in range(cantidad_changas):
            dia_changa = generador.randint(1, 28)
            monto_changa = generador.randint(20, 150)
            cobros_37.append((date(anio, mes, dia_changa), r(monto_changa), "Freelance y changas"))
    agregar("37 Día 20 fijo + changas", "dia_fijo", "20", cobros_37)

    cobros_38 = [
        (
            date(2025, 11, 3) + timedelta(days=7 * indice),
            r(generador.randint(90, 330)),
            "Freelance y changas",
        )
        for indice in range(60)
    ]
    agregar("38 Delivery, cobra todos los lunes", "dia_fijo", "1", cobros_38, 0.05, 8)

    cobros_39: list[tuple[date, Decimal, str]] = []
    for anio, mes in MESES:
        cobros_39.append((date(anio, mes, generador.randint(3, 6)), r(300), "Freelance y changas"))
        cobros_39.append((date(anio, mes, generador.randint(10, 14)), r(200), "Freelance y changas"))
        cobros_39.append((date(anio, mes, generador.randint(22, 27)), r(400), "Freelance y changas"))
    agregar("39 Tres clientes fijos", "dia_fijo", "1", cobros_39)

    cobros_40: list[tuple[date, Decimal, str]] = [
        (nhabil(anio, mes, 2), r(780), "Sueldo") for anio, mes in MESES
    ]
    for anio, mes in MESES:
        if generador.random() < 0.5:
            dia_suplencia = generador.randint(12, 16)
            monto_suplencia = generador.randint(60, 240)
            cobros_40.append((date(anio, mes, dia_suplencia), r(monto_suplencia), "Sueldo"))
    agregar("40 Docente: fijo 2.º hábil + suplencias", "regla", "dia_habil_2", cobros_40)

    cobros_41 = [
        (nhabil(anio, mes, 1), r(1000 * (1.02**indice)), "Sueldo")
        for indice, (anio, mes) in enumerate(MESES)
    ]
    agregar("41 Aumento de 2% por mes, 1.er hábil", "regla", "primer_dia_habil", cobros_41)

    cobros_42: list[tuple[date, Decimal, str]] = [
        (despues(date(anio, mes, generador.randint(9, 18))), r(150), "AUH y asignaciones")
        for anio, mes in MESES
    ]
    for anio, mes in MESES:
        for _ in range(8):
            dia_changa = generador.randint(1, 28)
            monto_changa = generador.randint(15, 60)
            cobros_42.append((date(anio, mes, dia_changa), r(monto_changa), "Freelance y changas"))
    agregar("42 AUH + changas", "dia_fijo", "10", cobros_42)

    return anotadas, reales
