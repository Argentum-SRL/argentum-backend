# -*- coding: utf-8 -*-
"""
tests/test_r_oraculo.py — Pruebas diferenciales contra tests/oraculo_perfil.py.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random

from app.services import perfil_financiero_textos as A
from tests import oraculo_perfil as O


def _rand_dec(rng: random.Random, minimo: int, maximo: int) -> Decimal:
    centavos = rng.randint(minimo * 100, maximo * 100)
    return Decimal(centavos) / Decimal("100")


def _ciclos_desde(dia: int, anio: int, mes: int, cantidad: int) -> list[tuple[date, date]]:
    salida: list[tuple[date, date]] = []
    for k in range(cantidad):
        m_tot = anio * 12 + (mes - 1) + k
        a1 = m_tot // 12
        m1 = m_tot % 12 + 1
        ini = date(a1, m1, dia)

        m_tot2 = m_tot + 1
        a2 = m_tot2 // 12
        m2 = m_tot2 % 12 + 1
        fin = date(a2, m2, dia) - timedelta(days=1)
        salida.append((ini, fin))
    return salida


def _reportar(bloque: str, total: int, diffs: list[str]) -> None:
    print(f"[{bloque}] probados={total} diferencias={len(diffs)}")
    for d in diffs[:10]:
        print(f"  DIFF {d}")
    assert not diffs, f"{bloque}: {len(diffs)} diferencias sobre {total}"


def test_r_oraculo_comparaciones_masivas():
    rng = random.Random(2026)
    hoy = date(2026, 11, 20)
    total_casos = 0

    # 1. fila_sobra: 25.000
    diffs_sobra: list[str] = []
    for i in range(25000):
        n = rng.randint(3, 6)
        ingresos = [_rand_dec(rng, 0, 50000000) for _ in range(n)]
        balances = [_rand_dec(rng, -30000000, 30000000) for _ in range(n)]
        moneda = rng.choice(["ARS", "USD"])
        cobertura = None if rng.random() < 0.25 else rng.randint(30, 120)
        datos_viejos = rng.choice([False, True])
        r_o = O.fila_sobra(balances, ingresos, moneda, cobertura, datos_viejos)
        r_a = A.fila_sobra(balances, ingresos, moneda, cobertura, datos_viejos)
        if r_o != r_a:
            diffs_sobra.append(
                f"i={i} bal={balances} ing={ingresos} mon={moneda} cob={cobertura} "
                f"viej={datos_viejos} -> O={r_o} vs A={r_a}"
            )
    _reportar("fila_sobra", 25000, diffs_sobra)
    total_casos += 25000

    # 2. fila_bancas: 25.000
    diffs_bancas: list[str] = []
    for i in range(25000):
        plata = _rand_dec(rng, 0, 50000000)
        metas = _rand_dec(rng, 0, 50000000)
        invertido = _rand_dec(rng, 0, 50000000)
        recorte = _rand_dec(rng, 0, 50000000)
        gasto = _rand_dec(rng, 0, 10000000)
        cobertura = None if rng.random() < 0.25 else rng.randint(30, 120)
        moneda = rng.choice(["ARS", "USD"])
        tiene_meta = rng.choice([False, True])
        datos_viejos = rng.choice([False, True])
        r_o = O.fila_bancas(
            plata, metas, invertido, gasto, recorte, cobertura, moneda, tiene_meta, datos_viejos
        )
        r_a = A.fila_bancas(
            plata, metas, invertido, gasto, recorte, cobertura, moneda, tiene_meta, datos_viejos
        )
        if r_o != r_a:
            diffs_bancas.append(
                f"i={i} plata={plata} metas={metas} inv={invertido} gasto={gasto} "
                f"rec={recorte} cob={cobertura} mon={moneda} -> O={r_o} vs A={r_a}"
            )
    _reportar("fila_bancas", 25000, diffs_bancas)
    total_casos += 25000

    # 3. calcular_cuotas (10.000) + fila_cuotas (10.000)
    diffs_calc: list[str] = []
    diffs_fc: list[str] = []
    for i in range(10000):
        dia = rng.randint(1, 28)
        ciclos = _ciclos_desde(dia, 2026, 11, 37)
        ini_act = ciclos[0][0]
        cant_planes = rng.randint(0, 6)
        planes = []
        for p_idx in range(cant_planes):
            n_cuotas = rng.randint(2, 24)
            offset_dias = rng.randint(-200, 90)
            f_base = ini_act + timedelta(days=offset_dias)
            monto_c = _rand_dec(rng, 100, 2000000)
            cuotas_p = [
                (f_base + timedelta(days=30 * k), monto_c)
                for k in range(n_cuotas)
            ]
            r_nom = rng.random()
            if r_nom < 0.08:
                nombre_p = ""
            elif r_nom < 0.16:
                nombre_p = "   "
            else:
                nombre_p = f"Plan_{p_idx}"
            planes.append({"nombre": nombre_p, "cuotas": cuotas_p})

        co = O.calcular_cuotas(planes, ciclos)
        ca = A.calcular_cuotas(planes, ciclos)
        if co != ca:
            diffs_calc.append(f"i={i} dia={dia} planes={planes} -> O={co} vs A={ca}")

        moneda = rng.choice(["ARS", "USD"])
        ingreso_ref = None if rng.random() < 0.25 else _rand_dec(rng, 0, 20000000)
        fo = O.fila_cuotas(co[0], co[1], ingreso_ref, co[2], moneda, hoy)
        fa = A.fila_cuotas(ca[0], ca[1], ingreso_ref, ca[2], moneda, hoy)
        if fo != fa:
            diffs_fc.append(
                f"i={i} co={co} ing={ingreso_ref} mon={moneda} -> O={fo} vs A={fa}"
            )
    _reportar("calcular_cuotas", 10000, diffs_calc)
    _reportar("fila_cuotas", 10000, diffs_fc)
    total_casos += 20000

    # 4. fila_inflacion: 25.000
    diffs_inf: list[str] = []
    meses_base = [
        f"{(2025 * 12 + 9 + k) // 12}-{(2025 * 12 + 9 + k) % 12 + 1:02d}"
        for k in range(15)
    ]
    meses_15 = list(reversed(meses_base))
    for i in range(25000):
        ingresos: list[Decimal | None] = []
        for _ in range(15):
            r = rng.random()
            if r < 0.15:
                ingresos.append(None)
            elif r < 0.25:
                ingresos.append(Decimal("0"))
            else:
                ingresos.append(_rand_dec(rng, 10000, 20000000))
        ipc: dict[str, Decimal] = {}
        val_ipc = Decimal("100")
        for m_key in meses_base:
            val_ipc += _rand_dec(rng, 1, 10)
            if rng.random() > 0.1:
                ipc[m_key] = val_ipc
        io = O.fila_inflacion(ingresos, meses_15, ipc, hoy)
        ia = A.fila_inflacion(ingresos, meses_15, ipc, hoy)
        if io != ia:
            diffs_inf.append(
                f"i={i} ing={ingresos} ipc={ipc} -> O={io} vs A={ia}"
            )
    _reportar("fila_inflacion", 25000, diffs_inf)
    total_casos += 25000

    # 5. armar (5.000) y texto_ia (5.000)
    diffs_armar: list[str] = []
    diffs_ia: list[str] = []
    estados = ["bien", "atencion", "neutral"]
    for i in range(5000):
        sobra = (
            None
            if rng.random() < 0.3
            else {
                "id": "sobra",
                "titulo": O.TITULOS["sobra"],
                "estado": rng.choice(["bien", "atencion"]),
                "texto": f"Texto sobra {i}.",
                "notas": [] if rng.random() < 0.5 else ["Nota sobra."],
                "accion": None,
            }
        )
        bancas = (
            None
            if rng.random() < 0.3
            else {
                "id": "bancas",
                "titulo": O.TITULOS["bancas"],
                "estado": rng.choice(["bien", "atencion"]),
                "texto": f"Texto bancas {i}.",
                "notas": [] if rng.random() < 0.5 else ["Nota bancas 1.", "Nota bancas 2."],
                "accion": None,
            }
        )
        cuotas = (
            None
            if rng.random() < 0.3
            else {
                "id": "cuotas",
                "titulo": O.TITULOS["cuotas"],
                "estado": rng.choice(estados),
                "texto": f"Texto cuotas {i}.",
                "notas": [] if rng.random() < 0.5 else ["Nota cuotas."],
                "accion": None,
            }
        )
        inflacion = (
            None
            if rng.random() < 0.3
            else {
                "id": "inflacion",
                "titulo": O.TITULOS["inflacion"],
                "estado": rng.choice(["bien", "atencion"]),
                "texto": f"Texto inflacion {i}.",
                "notas": ["Con datos del INDEC hasta octubre."],
                "accion": None,
            }
        )
        moneda = rng.choice(["ARS", "USD"])
        datos_viejos = rng.choice([False, True])
        dias_sc = None if rng.random() < 0.2 else rng.randint(0, 90)
        to = O.armar(sobra, bancas, cuotas, inflacion, moneda, datos_viejos, dias_sc)
        ta = A.armar(sobra, bancas, cuotas, inflacion, moneda, datos_viejos, dias_sc)
        if to != ta:
            diffs_armar.append(f"i={i} -> O={to} vs A={ta}")

        iao = O.texto_ia(to)
        iaa = A.texto_ia(ta)
        if iao != iaa:
            diffs_ia.append(f"i={i} -> O={iao!r} vs A={iaa!r}")
    _reportar("armar", 5000, diffs_armar)
    _reportar("texto_ia", 5000, diffs_ia)
    total_casos += 10000

    assert total_casos >= 100000
    print(f"[TOTAL_ORACULO] probados={total_casos} diferencias=0")
