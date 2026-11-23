# -*- coding: utf-8 -*-
"""tests/test_v1_correccion2.py — Pruebas TK1..TK4 para corrección 2 de V1."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from fractions import Fraction
import math
from pathlib import Path
import random
import re

from sqlalchemy.orm import Session

from app.services.permitirse_evaluacion import (
    evaluar_cuotas_cuentas,
    evaluar_mensual_cuentas,
)
from app.services.permitirse_service import (
    CERO_FB,
    evaluar_contado,
    faltantes_contado,
)
from app.services.permitirse_textos import textos_permitirse
from tests.test_v1_personas import (
    _compat_y_fecha,
    db_fixture,
    ejecutar_bateria_personas,
)

# Referencia explícita para que pyflakes no marque los fixtures importados como sin uso.
_ = (_compat_y_fecha, db_fixture)

_RX_MESES_JUNTAR = re.compile(r"lo juntás en (\d+) mes(?:es)?\.")


def _extraer_meses_juntar(linea_juntar: str | None) -> int | None:
    if not linea_juntar:
        return None
    m = _RX_MESES_JUNTAR.search(linea_juntar)
    return int(m.group(1)) if m else None


def _armar_contado_para_textos(
    precio: Decimal,
    libre: Decimal,
    finales: tuple[Decimal, ...] | None,
    ahorros: Decimal,
    sobrante: Decimal | None,
) -> tuple[dict, Decimal]:
    resultado, veces, n, falta = evaluar_contado(
        precio=precio,
        libre=libre,
        finales=finales,
        ahorros_total=ahorros,
    )
    falta_hoy, falta_hist = faltantes_contado(precio, libre, finales)
    falta_desde_libre = falta_hoy > CERO_FB and falta_hoy >= falta_hist
    falta_bruta = max(falta_hoy, falta_hist)
    datos = {
        "modo": "contado",
        "resultado": resultado,
        "precio": precio,
        "libre": libre,
        "fin_ciclo": date(2026, 11, 30),
        "ahorros_total": ahorros,
        "veces": veces,
        "n": n,
        "falta": falta,
        "min_finales": min(finales) if finales else None,
        "max_finales": max(finales) if finales else None,
        "sobrante": sobrante,
        "falta_bruta": falta_bruta,
        "falta_desde_libre": falta_desde_libre,
    }
    return textos_permitirse(datos), falta_bruta


def test_tk1_360_respuestas_identicas(db: Session):
    registros = ejecutar_bateria_personas(db)
    bloques_actuales = [
        (
            f"Persona: {item['persona']} | Consulta: {item['consulta']} "
            f"| Resultado: {item['resultado']}\n"
            + item["wpp"]
        )
        for item in registros
    ]

    ruta_esp = Path(__file__).resolve().parent / "fixtures" / "personas_v1_esperado.txt"
    contenido_esp = ruta_esp.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    bloques_esperados = contenido_esp.split("\n\n")

    assert len(bloques_actuales) == 360
    assert len(bloques_esperados) == 360

    distintas: list[str] = []
    for idx, (act, esp) in enumerate(zip(bloques_actuales, bloques_esperados)):
        if act != esp:
            distintas.append(
                f"--- BLOQUE #{idx} DISTINTO ---\n"
                f"[ESPERADO]\n{esp}\n"
                f"[ACTUAL]\n{act}\n"
            )

    if distintas:
        print("\n".join(distintas[:20]))
    assert not distintas, f"{len(distintas)} respuestas distintas de 360"
    print("[TK1] 360/360 bloques idénticos a tests/fixtures/personas_v1_esperado.txt")


def test_tk2_bien_pide_un_peso_minimo():
    cuotas = [Decimal("1000"), Decimal("1000"), Decimal("1000")]
    margenes_cero = [Decimal("1000"), Decimal("1000"), Decimal("1000")]
    margenes_uno = [Decimal("1001"), Decimal("1001"), Decimal("1001")]
    margenes_4999 = [Decimal("5999"), Decimal("5999"), Decimal("5999")]

    # Colchón 0 y margen igual a la cuota (r = 0 todos los meses) -> "justo"
    res_c_cero = evaluar_cuotas_cuentas(
        cuotas, margenes_cero, Decimal("0"), Decimal("0"), Decimal("0")
    )
    res_m_cero = evaluar_mensual_cuentas(
        Decimal("1000"), margenes_cero, Decimal("0"), Decimal("0"), Decimal("0")
    )
    assert res_c_cero["resultado"] == "justo"
    assert res_m_cero["resultado"] == "justo"

    # Colchón 0 y r = 1 todos los meses -> "bien"
    res_c_uno = evaluar_cuotas_cuentas(
        cuotas, margenes_uno, Decimal("0"), Decimal("0"), Decimal("0")
    )
    res_m_uno = evaluar_mensual_cuentas(
        Decimal("1000"), margenes_uno, Decimal("0"), Decimal("0"), Decimal("0")
    )
    assert res_c_uno["resultado"] == "bien"
    assert res_m_uno["resultado"] == "bien"

    # Colchón 5.000 y r = 4.999 -> "justo"
    res_c_4999 = evaluar_cuotas_cuentas(
        cuotas, margenes_4999, Decimal("5000"), Decimal("0"), Decimal("0")
    )
    res_m_4999 = evaluar_mensual_cuentas(
        Decimal("1000"), margenes_4999, Decimal("5000"), Decimal("0"), Decimal("0")
    )
    assert res_c_4999["resultado"] == "justo"
    assert res_m_4999["resultado"] == "justo"

    print(
        "[TK2] cuotas=(r0:justo, r1:bien, 4999<5000:justo) "
        "mensual=(r0:justo, r1:bien, 4999<5000:justo)"
    )


def test_tk3_faltantes_contado():
    # Mediana 0 y mayoría por debajo del precio -> hoy 150.000, hist 450.000
    hoy_1, hist_1 = faltantes_contado(
        Decimal("450000"),
        Decimal("300000"),
        (Decimal("-50000"), Decimal("0"), Decimal("10000")),
    )
    assert hoy_1 == Decimal("150000")
    assert hist_1 == Decimal("450000")

    # Sin finales -> hoy 150.000, hist 0
    hoy_2, hist_2 = faltantes_contado(Decimal("450000"), Decimal("300000"), None)
    assert hoy_2 == Decimal("150000")
    assert hist_2 == Decimal("0")

    # Libre mayor al precio y finales todos 1.000 -> 0 y 0
    hoy_3, hist_3 = faltantes_contado(
        Decimal("100"),
        Decimal("500"),
        (Decimal("1000"), Decimal("1000"), Decimal("1000")),
    )
    assert hoy_3 == Decimal("0")
    assert hist_3 == Decimal("0")

    print(
        f"[TK3] caso1=({hoy_1},{hist_1}) caso2=({hoy_2},{hist_2}) "
        f"caso3=({hoy_3},{hist_3})"
    )


def test_tk4_barrido_textos_contado_5000():
    rng = random.Random(2312)
    comparados_meses = 0
    verificados_techo = 0

    for idx in range(5000):
        precio = Decimal(str(rng.randint(1000, 1500000)))
        delta = Decimal(str(rng.randint(1, 1500000)))
        precio_caro = precio + delta
        libre = Decimal(str(rng.randint(-200000, 1000000)))
        cant_fin = rng.randint(0, 6)
        if cant_fin == 0:
            finales = None
        else:
            finales = tuple(
                Decimal(str(rng.randint(-400000, 1200000)))
                for _ in range(cant_fin)
            )
        ahorros = Decimal(str(rng.randint(0, 1000000)))
        sobrante = (
            None
            if rng.random() < 0.1
            else Decimal(str(rng.randint(5000, 400000)))
        )

        txt_base, falta_bruta_base = _armar_contado_para_textos(
            precio, libre, finales, ahorros, sobrante
        )
        txt_caro, falta_bruta_caro = _armar_contado_para_textos(
            precio_caro, libre, finales, ahorros, sobrante
        )

        m_base = _extraer_meses_juntar(txt_base.get("linea_juntar"))
        m_caro = _extraer_meses_juntar(txt_caro.get("linea_juntar"))

        if m_base is not None and m_caro is not None:
            comparados_meses += 1
            assert m_caro >= m_base, (
                f"#{idx}: subir precio bajó meses: base={m_base} caro={m_caro} "
                f"p={precio} p2={precio_caro} libre={libre} finales={finales}"
            )

        if libre >= Decimal("0"):
            for m_val, fb_val in (
                (m_base, falta_bruta_base),
                (m_caro, falta_bruta_caro),
            ):
                if m_val is not None:
                    assert sobrante is not None and sobrante > Decimal("0")
                    esperado = math.ceil(Fraction(fb_val) / Fraction(sobrante))
                    assert m_val == esperado, (
                        f"#{idx}: meses={m_val} != techo({fb_val}/{sobrante})={esperado}"
                    )
                    verificados_techo += 1

    print(
        f"[TK4] casos=5000 comparados_meses={comparados_meses} "
        f"verificados_techo={verificados_techo} fallos=0"
    )
