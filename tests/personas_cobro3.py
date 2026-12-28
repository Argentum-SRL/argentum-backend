"""
Tercera tanda de personas sintéticas: más de un trabajo, cobros partidos, extras adentro del
sueldo y gente que carga mal. Lo real: (fecha, monto, subcategoría). Lo anotado suma la fecha
en que se cargó.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random
from typing import Callable

from tests.personas_cobro import MESES, despues, nhabil, r, uhabil

CobroReal = tuple[date, Decimal, str]
CobroAnotado = tuple[date, Decimal, str, date]
PersonaReal = tuple[str, str, list[CobroReal]]
PersonaAnotada = tuple[str, str, list[CobroAnotado]]


def P3() -> tuple[dict[str, PersonaAnotada], dict[str, PersonaReal]]:
    """Devuelve (anotadas, reales) para la tercera tanda de 16 personas."""
    anotadas: dict[str, PersonaAnotada] = {}
    reales: dict[str, PersonaReal] = {}
    sueldo = "Sueldo"

    def agregar(
        clave: str,
        tipo_ciclo: str,
        valor_ciclo: str,
        lista_real: list[CobroReal],
        transformar_mal: Callable[[list[CobroReal]], list[CobroAnotado]] | None = None,
    ) -> None:
        ordenada_real = sorted(lista_real, key=lambda item: item[0])
        reales[clave] = (tipo_ciclo, valor_ciclo, ordenada_real)
        if transformar_mal is None:
            lista_anotada = [(fecha, monto, sub, fecha) for fecha, monto, sub in ordenada_real]
        else:
            lista_anotada = transformar_mal(ordenada_real)
        anotadas[clave] = (
            tipo_ciclo,
            valor_ciclo,
            sorted(lista_anotada, key=lambda item: (item[3], item[0])),
        )

    generador = random.Random(303)

    def mensual(
        fn_fecha: Callable[[int, int], date],
        fn_monto: Callable[[int], int | float] = lambda indice: 1000,
        subcategoria: str = sueldo,
    ) -> list[CobroReal]:
        return [
            (fn_fecha(anio, mes), r(fn_monto(indice)), subcategoria)
            for indice, (anio, mes) in enumerate(MESES)
        ]

    def primer_habil(anio: int, mes: int) -> date:
        return nhabil(anio, mes, 1)

    def anio_mes(fecha: date) -> tuple[int, int]:
        return fecha.year, fecha.month

    agregar(
        "50 Dos trabajos: 300 el 5 y 400 el 12",
        "dia_fijo",
        "5",
        mensual(lambda anio, mes: despues(date(anio, mes, 5)), lambda indice: 300)
        + mensual(lambda anio, mes: despues(date(anio, mes, 12)), lambda indice: 400),
    )
    agregar(
        "51 Dos trabajos casi juntos: 300 el 1.º hábil, 400 el 7",
        "regla",
        "primer_dia_habil",
        mensual(primer_habil, lambda indice: 300)
        + mensual(lambda anio, mes: despues(date(anio, mes, 7)), lambda indice: 400),
    )
    agregar(
        "52 Dos trabajos, gana uno u otro según el mes",
        "dia_fijo",
        "3",
        mensual(lambda anio, mes: date(anio, mes, 3), lambda indice: generador.randint(280, 420))
        + mensual(
            lambda anio, mes: date(anio, mes, 18),
            lambda indice: generador.randint(280, 420),
        ),
    )
    agregar(
        "53 Carla: 1.000 el 1, 450 el 12; retroactivo de 300 en septiembre",
        "dia_fijo",
        "1",
        mensual(
            lambda anio, mes: date(anio, mes, 1),
            lambda indice: 1300 if indice == 10 else 1000,
        )
        + mensual(lambda anio, mes: date(anio, mes, 12), lambda indice: 450),
    )
    agregar(
        "54 Mitad por banco (4.º hábil), resto en mano a los días",
        "regla",
        "dia_habil_4",
        mensual(lambda anio, mes: nhabil(anio, mes, 4), lambda indice: 600)
        + mensual(
            lambda anio, mes: nhabil(anio, mes, 4) + timedelta(days=generador.randint(1, 6)),
            lambda indice: 400,
        ),
    )
    agregar(
        "55 Bono de 600 adentro del sueldo en octubre",
        "regla",
        "primer_dia_habil",
        mensual(primer_habil, lambda indice: 1600 if indice == 11 else 1000),
    )
    agregar(
        "56 Aumento de 8% por mes",
        "regla",
        "primer_dia_habil",
        mensual(primer_habil, lambda indice: 1000 * (1.08**indice)),
    )

    def base_sueldo() -> list[CobroReal]:
        return mensual(primer_habil)

    agregar(
        "60 Anota dos veces el sueldo de octubre",
        "regla",
        "primer_dia_habil",
        base_sueldo(),
        lambda lista: [(fecha, monto, sub, fecha) for fecha, monto, sub in lista]
        + [
            (fecha, monto, sub, fecha)
            for fecha, monto, sub in lista
            if anio_mes(fecha) == (2026, 10)
        ],
    )
    agregar(
        "61 En octubre lo anota en otra categoría",
        "regla",
        "primer_dia_habil",
        base_sueldo(),
        lambda lista: [
            (
                fecha,
                monto,
                "Bonos y extras" if anio_mes(fecha) == (2026, 10) else sub,
                fecha,
            )
            for fecha, monto, sub in lista
        ],
    )
    agregar(
        "62 En octubre le falta un cero",
        "regla",
        "primer_dia_habil",
        base_sueldo(),
        lambda lista: [
            (fecha, monto / 10 if anio_mes(fecha) == (2026, 10) else monto, sub, fecha)
            for fecha, monto, sub in lista
        ],
    )
    agregar(
        "63 En octubre le sobra un cero",
        "regla",
        "primer_dia_habil",
        base_sueldo(),
        lambda lista: [
            (fecha, monto * 10 if anio_mes(fecha) == (2026, 10) else monto, sub, fecha)
            for fecha, monto, sub in lista
        ],
    )
    agregar(
        "64 Carga todo junto el último día del mes",
        "regla",
        "primer_dia_habil",
        base_sueldo(),
        lambda lista: [
            (fecha, monto, sub, uhabil(fecha.year, fecha.month))
            for fecha, monto, sub in lista
        ],
    )

    atrasos_carga = [0, 3, 1, 6, 2, 0, 9, 4, 1, 3, 0, 7, 2, 5]
    agregar(
        "65 Lo anota días después, con la fecha del día en que lo carga",
        "regla",
        "primer_dia_habil",
        base_sueldo(),
        lambda lista: [
            (
                fecha + timedelta(days=demora),
                monto,
                sub,
                fecha + timedelta(days=demora),
            )
            for (fecha, monto, sub), demora in zip(lista, atrasos_carga)
        ],
    )
    agregar(
        "66 No carga nada en septiembre y octubre",
        "regla",
        "primer_dia_habil",
        base_sueldo(),
        lambda lista: [
            (fecha, monto, sub, fecha)
            for fecha, monto, sub in lista
            if anio_mes(fecha) not in ((2026, 9), (2026, 10))
        ],
    )

    def juntar_a_veces(lista: list[CobroReal]) -> list[CobroAnotado]:
        salida: list[CobroAnotado] = []
        for anio, mes in MESES:
            del_mes = [item for item in lista if anio_mes(item[0]) == (anio, mes)]
            if generador.random() < 0.6:
                salida.append((del_mes[0][0], del_mes[0][1], sueldo, del_mes[0][0]))
                salida.append((del_mes[1][0], del_mes[1][1], sueldo, del_mes[1][0]))
            else:
                salida.append(
                    (del_mes[1][0], del_mes[0][1] + del_mes[1][1], sueldo, del_mes[1][0])
                )
        return salida

    agregar(
        "67 Junta los dos trabajos en un solo ingreso, a veces",
        "regla",
        "primer_dia_habil",
        mensual(primer_habil, lambda indice: 800)
        + mensual(lambda anio, mes: date(anio, mes, 10), lambda indice: 500),
        juntar_a_veces,
    )

    cobros_68 = [
        (
            date(2025, 11, 28)
            + timedelta(days=int(30.44 * indice))
            + timedelta(days=generador.choice([0, 1, 2, 3])),
            r(900),
            sueldo,
        )
        for indice in range(14)
    ]
    agregar("68 Cobro del 30 que a veces entra el 1 o el 2", "dia_fijo", "30", cobros_68)

    return anotadas, reales
