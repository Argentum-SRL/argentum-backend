# -*- coding: utf-8 -*-
"""tests/test_v1_invariantes.py — C1..C10 (20.000 casos) e I1..I10 (1.500 consultas)."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import random
import re
import sqlite3
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.core.reglas_texto_wpp import partir_lineas_wpp
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.expectativa_inflacion import ExpectativaInflacion
from app.routers.whatsapp.handlers_permitirse import armar_respuesta_permitirse
from app.services.conveniencia_motor import resolver_conveniencia
from app.services.permitirse_evaluacion import ORDEN_RESULTADOS
from app.services.permitirse_service import recolectar, resolver_consulta
from app.utils.fecha import TZ_ARGENTINA
from tests.test_permitirse_bateria_t1 import _armar_persona, _seed_catalogo

HOY_FIJO = date(2026, 11, 17)
VENTA_FIJA = Decimal("1450.00")
COMPRA_FIJA = Decimal("1400.00")
ORDEN_CONV = {
    "conviene_contado": 0,
    "indiferente": 1,
    "conviene_cuotas": 2,
}


@pytest.fixture(autouse=True)
def _compat_y_fecha(monkeypatch):
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid = types.Uuid.bind_processor

    def _safe_uuid(self, dialect):
        proc = orig_uuid(self, dialect)
        if proc is None:
            return None

        def process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return process

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    for mod in (
        "app.utils.fecha",
        "app.services.conveniencia_motor",
        "app.services.cotizacion_reciente",
        "app.services.inflacion_esperada_service",
        "app.services.permitirse_service",
        "app.services.fin_de_mes_service",
        "app.services.frescura_service",
        "app.services.compromisos_service",
        "app.services.ingreso_habitual_service",
        "app.services.definiciones_service",
        "app.services.pagos_proximos_service",
        "app.services.dolar_service",
        "app.services.tools_service",
    ):
        monkeypatch.setattr(f"{mod}.hoy_argentina", lambda: HOY_FIJO, raising=False)

    yield

    if not had_sqlite:
        if (
            hasattr(JSONB, "_compiler_dispatcher")
            and hasattr(JSONB._compiler_dispatcher, "specs")
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture(name="db")
def db_fixture():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={
            "check_same_thread": False,
        },
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_cls()

    db.add(
        CotizacionDolar(
            fecha=HOY_FIJO,
            tipo="oficial",
            compra=COMPRA_FIJA,
            venta=VENTA_FIJA,
            promedio=Decimal("1425.00"),
            fecha_registro=datetime(2026, 11, 17, 10, 0, tzinfo=TZ_ARGENTINA),
        )
    )
    for m_idx in range(1, 13):
        anio = HOY_FIJO.year + (HOY_FIJO.month + m_idx - 1) // 12
        mes = (HOY_FIJO.month + m_idx - 1) % 12 + 1
        db.add(
            ExpectativaInflacion(
                relevamiento="2026-10",
                periodo=f"{anio:04d}-{mes:02d}",
                valor=Decimal("2.0"),
            )
        )
    db.commit()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def _chequear_higiene_texto(texto: str) -> None:
    for proh in ("None", "REM", "TNA", "ARS", "USD", "$-", "US$-"):
        assert proh not in texto, f"Texto inválido contiene {proh!r}: {texto}"
    assert not re.search(r"\bnan\b", texto, re.IGNORECASE), f"nan en {texto}"
    assert not re.search(r"\binf\b", texto, re.IGNORECASE), f"inf en {texto}"


def test_c1_a_c10_conveniencia_20000(db: Session):
    rng = random.Random(2026)
    casos = 20000
    conteos = {f"C{i}": 0 for i in range(1, 11)}
    combos = [("ARS", "ARS"), ("USD", "ARS"), ("ARS", "USD"), ("USD", "USD")]
    plazos = list(range(1, 25)) + [30, 36, 48]

    for idx in range(casos):
        mon_cont, mon_cuo = combos[idx % 4]
        sin_int = rng.random() < 0.25
        contado_dec = (
            Decimal(rng.randint(10000, 1000000)) / Decimal("100")
            if mon_cont == "USD"
            else Decimal(rng.randint(1000000, 1000000000)) / Decimal("100")
        )
        cant = rng.choice(plazos)
        inf = Decimal(rng.randint(0, 1500)) / Decimal("100")

        entrada: dict = {
            "precio_contado": float(contado_dec),
            "cantidad_cuotas": cant,
            "moneda_contado": mon_cont,
            "moneda_cuotas": mon_cuo,
            "inflacion_mensual": float(inf),
        }
        if sin_int:
            entrada["sin_interes"] = True
            cuota_dec = None
        else:
            base_ref = contado_dec
            if mon_cont != mon_cuo:
                base_ref = (
                    (contado_dec * VENTA_FIJA)
                    if mon_cont == "USD"
                    else (contado_dec / VENTA_FIJA)
                )
            factor = Decimal(rng.randint(60, 180)) / Decimal("100")
            cuota_dec = ((base_ref * factor) / Decimal(cant)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if cuota_dec <= Decimal("0"):
                cuota_dec = Decimal("1.00")
            entrada["valor_cuota"] = float(cuota_dec)

        # C10: nunca excepción con datos válidos
        res = resolver_conveniencia(db, HOY_FIJO, entrada)
        conteos["C10"] += 1

        # C1: más inflación nunca empeora cuotas
        if mon_cuo == "ARS":
            ent_inf = dict(entrada)
            ent_inf["inflacion_mensual"] = float(inf + Decimal("3.0"))
            res_inf = resolver_conveniencia(db, HOY_FIJO, ent_inf)
            assert ORDEN_CONV[res_inf["resultado"]] >= ORDEN_CONV[res["resultado"]]
            conteos["C1"] += 1

        # C2: una cuota más cara nunca mejora cuotas
        if not sin_int and cuota_dec is not None:
            ent_cara = dict(entrada)
            ent_cara["valor_cuota"] = float(
                (cuota_dec * Decimal("1.10") + Decimal("0.01")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            )
            res_cara = resolver_conveniencia(db, HOY_FIJO, ent_cara)
            assert ORDEN_CONV[res_cara["resultado"]] <= ORDEN_CONV[res["resultado"]]
            conteos["C2"] += 1

        # C3: sin interés en pesos con inflación > 0 nunca da conviene_contado
        if sin_int and mon_cuo == "ARS" and inf > Decimal("0"):
            assert res["resultado"] != "conviene_contado"
            conteos["C3"] += 1

        # C4: |total_mostrado - cuota_mostrada * cantidad| <= 0.01 * cantidad
        tot_d = Decimal(str(res["precio_total_cuotas_nominal"]))
        cuo_d = Decimal(str(res["valor_cuota"]))
        assert abs(tot_d - cuo_d * Decimal(cant)) <= Decimal("0.01") * Decimal(cant)
        conteos["C4"] += 1

        # C5: título y línea 2 coherentes con extra
        titulos_esp = {
            "conviene_cuotas": "Te conviene en cuotas.",
            "conviene_contado": "Te conviene de contado.",
            "indiferente": "Da casi lo mismo.",
        }
        assert res["titulo"] == titulos_esp[res["resultado"]]
        extra_d = Decimal(str(res["extra"]))
        l2 = res["linea_2"]
        if extra_d > Decimal("0"):
            assert " más que de contado" in l2
        elif extra_d < Decimal("0"):
            assert " menos que de contado" in l2
        else:
            assert ", lo mismo que de contado." in l2
        conteos["C5"] += 1

        # C6: con cuotas en dólares, vp = total
        if mon_cuo == "USD":
            vp_d = Decimal(str(res["costo_real_cuotas"]))
            diff_cuo = cuo_d * Decimal(cant) - Decimal(str(res["contado_usado"]))
            if not sin_int and diff_cuo > Decimal("0.01") * Decimal(cant):
                assert vp_d == tot_d
            else:
                assert abs(vp_d - tot_d) <= Decimal("0.01") * Decimal(cant)
            conteos["C6"] += 1

        # C7: contado US$X con venta V == contado $(X*V) en ARS
        if mon_cont == "USD" and mon_cuo == "ARS":
            ent_ars = dict(entrada)
            ent_ars["moneda_contado"] = "ARS"
            ent_ars["precio_contado"] = res["contado_usado"]
            res_ars = resolver_conveniencia(db, HOY_FIJO, ent_ars)
            assert res_ars["resultado"] == res["resultado"]
            assert res_ars["precio_total_cuotas_nominal"] == res["precio_total_cuotas_nominal"]
            assert res_ars["costo_real_cuotas"] == res["costo_real_cuotas"]
            conteos["C7"] += 1

        # C8 y C9: líneas WPP <= 90 y textos limpios
        lineas = [res["titulo"], res["linea_2"], res["linea_3"]]
        if res.get("linea_cotizacion"):
            lineas.append(res["linea_cotizacion"])
        wpp = partir_lineas_wpp("\n".join(lineas))
        for ln in wpp.splitlines():
            assert len(ln) <= 90, f"Línea > 90: {ln}"
        conteos["C8"] += 1

        for txt in [*lineas, wpp]:
            _chequear_higiene_texto(txt)
        conteos["C9"] += 1

    for k, val in conteos.items():
        print(f"Invariante {k}: {val} casos probados, 0 fallos")
        assert val > 0


def test_i1_a_i10_permitirse_1500(db: Session):
    db.query(CotizacionDolar).delete()
    db.commit()
    cats = _seed_catalogo(db)
    rng = random.Random(2027)
    conteos = {f"I{i}": 0 for i in range(1, 11)}
    total_consultas = 0

    for idx in range(60):
        u = _armar_persona(db, rng, idx, cats)
        datos = recolectar(db, u, hoy=HOY_FIJO)

        for _ in range(25):
            total_consultas += 1
            moneda_q = rng.choice(["ARS", "USD"])
            if moneda_q == "USD":
                precio = Decimal(str(rng.choice([25, 90, 300, 900, 2200])))
            else:
                precio = Decimal(str(rng.choice([15000, 80000, 250000, 900000, 3500000])))
            modo = rng.choice(["contado", "cuotas", "mensual"])
            cuotas = rng.randint(1, 24) if modo == "cuotas" else 1
            tiene_int = (modo == "cuotas") and (rng.random() < 0.4)
            tna = Decimal(str(rng.choice([40, 80, 120]))) if tiene_int else None

            # I8: nunca excepción
            res = resolver_consulta(
                db, u, datos, precio, modo, cuotas, tiene_int, tna, HOY_FIJO, moneda_q
            )
            conteos["I8"] += 1

            cons_wpp = {
                "modo": modo,
                "cantidad_cuotas": cuotas,
                "nota_interes": False,
                "moneda": moneda_q,
            }
            wpp = armar_respuesta_permitirse(res, cons_wpp)
            for ln in wpp.splitlines():
                assert len(ln) <= 90, f"WPP > 90: {ln}"
            conteos["I6"] += 1

            textos = [
                res.get("titulo") or "",
                res.get("linea_principal") or "",
                *(res.get("lineas_plan") or []),
                res.get("linea_ahorros") or "",
                res.get("linea_liberacion") or "",
                res.get("linea_compensar") or "",
                res.get("linea_frescura") or "",
                res.get("linea_espera") or "",
                res.get("linea_cotizacion") or "",
                res.get("linea_cuentas") or "",
                res.get("linea_reintegro") or "",
                res.get("linea_juntar") or "",
                wpp,
            ]
            for t in textos:
                _chequear_higiene_texto(t)
            conteos["I9"] += 1

            # I10: con precio en USD, todos los montos salvo línea cotización en US$
            if moneda_q == "USD":
                sin_cot = [
                    res.get("titulo") or "",
                    res.get("linea_principal") or "",
                    *(res.get("lineas_plan") or []),
                    res.get("linea_ahorros") or "",
                    res.get("linea_liberacion") or "",
                    res.get("linea_compensar") or "",
                    res.get("linea_frescura") or "",
                    res.get("linea_espera") or "",
                    res.get("linea_cuentas") or "",
                    res.get("linea_reintegro") or "",
                    res.get("linea_juntar") or "",
                ]
                for ln_w in wpp.splitlines():
                    if not ln_w.startswith("Lo calculé con el dólar oficial"):
                        sin_cot.append(ln_w)
                for t in sin_cot:
                    assert not re.search(r"(?<!US)\$", t), f"Monto sin US$: {t}"
                conteos["I10"] += 1

            # I1: subir el precio nunca mejora
            res_caro = resolver_consulta(
                db, u, datos, precio * Decimal("2"), modo, cuotas,
                tiene_int, tna, HOY_FIJO, moneda_q,
            )
            ord_caro = ORDEN_RESULTADOS[res_caro["resultado"]]
            ord_act = ORDEN_RESULTADOS[res["resultado"]]
            assert ord_caro <= ord_act
            conteos["I1"] += 1

            # I2: sin interés, si contado da bien o justo, cuotas nunca ahorros/no_alcanza
            res_cont = resolver_consulta(
                db, u, datos, precio, "contado", 1, False, None, HOY_FIJO, moneda_q
            )
            cuotas_sin = cuotas if modo == "cuotas" else rng.randint(2, 12)
            res_cuo_sin = resolver_consulta(
                db, u, datos, precio, "cuotas", cuotas_sin, False, None, HOY_FIJO, moneda_q
            )
            if res_cont["resultado"] in ("bien", "justo"):
                assert res_cuo_sin["resultado"] not in ("ahorros", "no_alcanza")
            conteos["I2"] += 1

            # I3: con interés nunca da mejor que sin interés
            res_cuo_con = resolver_consulta(
                db, u, datos, precio, "cuotas", cuotas_sin, True, Decimal("60"),
                HOY_FIJO, moneda_q,
            )
            ord_con = ORDEN_RESULTADOS[res_cuo_con["resultado"]]
            ord_sin = ORDEN_RESULTADOS[res_cuo_sin["resultado"]]
            assert ord_con <= ord_sin
            conteos["I3"] += 1

            # I4: datos viejos nunca da bien
            datos_viejos = replace(datos, estado_fdm="datos_viejos", dias_sin_cargar=40)
            res_v = resolver_consulta(
                db, u, datos_viejos, precio, modo, cuotas, tiene_int, tna, HOY_FIJO, moneda_q
            )
            assert res_v["resultado"] != "bien"
            conteos["I4"] += 1

            # I5: más plata nunca empeora
            datos_mas = replace(
                datos,
                libre=datos.libre + Decimal("500000"),
                finales=tuple(f + Decimal("500000") for f in datos.finales),
                ahorros_total=datos.ahorros_total + Decimal("500000"),
            )
            res_m = resolver_consulta(
                db, u, datos_mas, precio, modo, cuotas, tiene_int, tna, HOY_FIJO, moneda_q
            )
            ord_mas = ORDEN_RESULTADOS[res_m["resultado"]]
            assert ord_mas >= ord_act
            conteos["I5"] += 1

            # I7: precio US$X == precio $(X * venta)
            if moneda_q == "USD":
                precio_ars = (precio * VENTA_FIJA).quantize(Decimal("0.01"))
                res_ars = resolver_consulta(
                    db, u, datos, precio_ars, modo, cuotas, tiene_int, tna, HOY_FIJO, "ARS"
                )
                assert res["resultado"] == res_ars["resultado"]
                conteos["I7"] += 1

    assert total_consultas == 1500
    for inv, cant in conteos.items():
        print(f"Invariante {inv}: {cant} casos probados, 0 fallos")
        assert cant > 0
