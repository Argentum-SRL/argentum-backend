# -*- coding: utf-8 -*-
"""
tests/test_r_invariantes.py — 60 personas al azar y verificación de invariantes I1 a I8.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import random
import re

import pytest

from app.core.database import Base
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.meta import EstadoMeta, Meta
from app.models.transaccion import TipoTransaccion
from app.models.usuario import Moneda
from app.services.frescura_service import calcular_frescura
from app.services.perfil_financiero_service import tarjeta_perfil
from app.services.perfil_financiero_textos import texto_ia
from tests import oraculo_perfil as O
from tests.personas_r import (
    HOY_R,
    _meses_desde,
    agregar_plan_cuotas_r,
    agregar_tx_r,
    cats_r,
    configurar_sqlite_compat,
    crear_billetera_r,
    crear_sesion_sqlite,
    crear_tarjeta_r,
    crear_usuario_r,
    limpiar_sqlite_compat,
    parchear_hoy,
)

ORDEN_FIJO = ["sobra", "bancas", "cuotas", "inflacion"]
PROHIBIDAS_I2 = (
    "None",
    "nan",
    "inf",
    "ARS",
    "USD",
    "$-",
    "US$-",
    "Confianza",
    "continuidad",
    "volatilidad",
    "percentil",
    "REM",
    "TNA",
)


@pytest.fixture(autouse=True)
def _entorno_inv(monkeypatch):
    had_sqlite = configurar_sqlite_compat(monkeypatch)
    parchear_hoy(monkeypatch, HOY_R)
    yield
    limpiar_sqlite_compat(had_sqlite)


def _cargar_cotizaciones_extra(db) -> None:
    for k in range(18):
        m_tot = 2025 * 12 + 4 + k
        a = m_tot // 12
        m = m_tot % 12 + 1
        for d in (1, 5, 10, 15, 20):
            f = date(a, m, d)
            if f >= HOY_R:
                continue
            db.add(
                CotizacionDolar(
                    fecha=f,
                    tipo="oficial",
                    compra=Decimal("1350.00"),
                    venta=Decimal("1400.00"),
                    promedio=Decimal("1375.00"),
                )
            )
    db.commit()


def _armar_persona_azar(db, rng: random.Random, idx: int):
    c = cats_r(db)
    modo_cfg = rng.choice(["pesos", "mixto", "dolares"])
    mon_p = Moneda.USD if modo_cfg == "dolares" else Moneda.ARS
    u = crear_usuario_r(db, f"inv_{idx}@argentum.com", mon_p)
    b_ars = crear_billetera_r(
        db, u.id, "Galicia", Moneda.ARS, Decimal(str(rng.randint(0, 5000000)))
    )
    b_usd = None
    if modo_cfg in ("mixto", "dolares") or rng.random() < 0.5:
        b_usd = crear_billetera_r(
            db, u.id, "Dólares", Moneda.USD, Decimal(str(rng.randint(0, 5000)))
        )
    if rng.random() < 0.5:
        crear_billetera_r(
            db,
            u.id,
            "Inversion",
            Moneda.ARS,
            Decimal(str(rng.randint(10000, 2000000))),
            es_inversion=True,
        )

    if rng.random() < 0.4:
        db.add(
            Meta(
                usuario_id=u.id,
                nombre=rng.choice(["Colchón de respaldo", "Fondo de Emergencia"]),
                monto_objetivo=Decimal("3000000"),
                monto_actual=Decimal(str(rng.randint(10000, 1500000))),
                moneda=Moneda.ARS,
                estado=rng.choice([EstadoMeta.ACTIVA, EstadoMeta.PAUSADA]),
            )
        )
    if rng.random() < 0.4:
        db.add(
            Meta(
                usuario_id=u.id,
                nombre="Vacaciones",
                monto_objetivo=Decimal("1000000"),
                monto_actual=Decimal("200000"),
                moneda=Moneda.ARS,
                estado=EstadoMeta.ACTIVA,
            )
        )

    n_ciclos = rng.randint(0, 15)
    tipo_ing = rng.choice(["fijo", "variable", "ninguno"])
    datos_viejos_flag = rng.choice([False, True])
    ciclos_fechas = list(reversed(_meses_desde(2025, 8, 15, 1)))[:n_ciclos]
    if datos_viejos_flag:
        ciclos_fechas = [f for f in ciclos_fechas if f < date(2026, 10, 1)]

    for f_ini in ciclos_fechas:
        if tipo_ing != "ninguno":
            if b_usd is not None and (modo_cfg == "dolares" or rng.random() < 0.3):
                monto_u = Decimal(str(rng.randint(500, 3000)))
                agregar_tx_r(
                    db,
                    u.id,
                    b_usd.id,
                    c["Sueldo"],
                    TipoTransaccion.INGRESO,
                    Moneda.USD,
                    monto_u,
                    f_ini,
                )
            else:
                base_a = 1200000 if tipo_ing == "fijo" else rng.randint(700000, 1800000)
                agregar_tx_r(
                    db,
                    u.id,
                    b_ars.id,
                    c["Sueldo"],
                    TipoTransaccion.INGRESO,
                    Moneda.ARS,
                    Decimal(str(base_a)),
                    f_ini,
                )
        if b_usd is not None and (modo_cfg in ("mixto", "dolares")):
            agregar_tx_r(
                db,
                u.id,
                b_usd.id,
                c["Supermercado"],
                TipoTransaccion.EGRESO,
                Moneda.USD,
                Decimal(str(rng.randint(50, 800))),
                f_ini.replace(day=15),
            )
        else:
            agregar_tx_r(
                db,
                u.id,
                b_ars.id,
                c["Supermercado"],
                TipoTransaccion.EGRESO,
                Moneda.ARS,
                Decimal(str(rng.randint(300000, 1100000))),
                f_ini.replace(day=5),
            )
            if rng.random() < 0.6:
                agregar_tx_r(
                    db,
                    u.id,
                    b_ars.id,
                    c["Restaurantes"],
                    TipoTransaccion.EGRESO,
                    Moneda.ARS,
                    Decimal(str(rng.randint(50000, 200000))),
                    f_ini.replace(day=12),
                )

    if not datos_viejos_flag and n_ciclos > 0:
        agregar_tx_r(
            db,
            u.id,
            b_ars.id,
            c["Supermercado"],
            TipoTransaccion.EGRESO,
            Moneda.ARS,
            Decimal("25000"),
            date(2026, 11, 18),
        )

    tarjeta = crear_tarjeta_r(db, u.id, b_ars.id, "Visa", Moneda.ARS)
    if rng.random() < 0.5 and not datos_viejos_flag:
        agregar_plan_cuotas_r(
            db=db,
            usuario_id=u.id,
            billetera_id=b_ars.id,
            tarjeta_id=tarjeta.id,
            cat_sub=c["Supermercado"],
            nombre="Compra_Pesos",
            moneda=Moneda.ARS,
            fecha_padre=date(2026, 10, 15),
            monto_cuota=Decimal(str(rng.randint(20000, 250000))),
            vencimientos=_meses_desde(2026, 11, rng.randint(2, 12), 10),
        )
    if rng.random() < 0.3 and b_usd is not None and not datos_viejos_flag:
        agregar_plan_cuotas_r(
            db=db,
            usuario_id=u.id,
            billetera_id=b_usd.id,
            tarjeta_id=tarjeta.id,
            cat_sub=c["Supermercado"],
            nombre="Compra_Dolares",
            moneda=Moneda.USD,
            fecha_padre=date(2026, 11, 2),
            monto_cuota=Decimal(str(rng.randint(20, 200))),
            vencimientos=_meses_desde(2026, 11, rng.randint(2, 6), 10),
        )

    db.commit()
    return u, n_ciclos


def test_r_invariantes_60_personas(monkeypatch):
    rng = random.Random(2027)
    engine, db = crear_sesion_sqlite()
    total_filas = 0
    try:
        _cargar_cotizaciones_extra(db)
        for i in range(60):
            u, n_ciclos = _armar_persona_azar(db, rng, i)
            cob_azar = rng.choice([None, 40, 80, 100])
            monkeypatch.setattr(
                "app.services.perfil_financiero_service.cobertura_usuario",
                lambda _db, _uid, _hoy, v=cob_azar: v,
            )

            # I1: nunca una excepción
            resp = tarjeta_perfil(db, u, hoy=HOY_R)
            filas = resp["filas"]
            total_filas += len(filas)

            # I2: textos sin palabras prohibidas
            textos_visibles = [resp["titulo"]]
            for campo in ("subtitulo", "resumen", "aviso"):
                if resp[campo] is not None:
                    textos_visibles.append(resp[campo])
            for f in filas:
                textos_visibles.append(f["titulo"])
                textos_visibles.append(f["texto"])
                textos_visibles.extend(f["notas"])
            for txt in textos_visibles:
                for proh in PROHIBIDAS_I2:
                    if proh in ("inf", "nan"):
                        patron = rf"\b{proh}\b"
                        assert not re.search(patron, txt), f"Prohibida {proh!r} en {txt!r}"
                    else:
                        assert proh not in txt, f"Prohibida {proh!r} en {txt!r}"

            # I3: orden fijo y mínimo de ciclos
            ids = [f["id"] for f in filas]
            indices = [ORDEN_FIJO.index(fid) for fid in ids]
            assert indices == sorted(indices)
            ciclos_datos = int(resp["valores"]["ciclos_con_datos"])
            if "sobra" in ids:
                assert ciclos_datos >= 3
            if "bancas" in ids:
                assert ciclos_datos >= 1
            if "inflacion" in ids:
                assert n_ciclos >= 6

            # I4: resumen exacto
            con_estado = [f for f in filas if f["estado"] in ("bien", "atencion")]
            if len(con_estado) < 2:
                assert resp["resumen"] is None
            else:
                bien_cnt = sum(1 for f in con_estado if f["estado"] == "bien")
                assert resp["resumen"] == f"Venís bien en {bien_cnt} de {len(con_estado)}."

            # I5: acción solo en bancas, monto > 0, moneda igual a la tarjeta
            for f in filas:
                if f["accion"] is not None:
                    assert f["id"] == "bancas"
                    assert f["accion"]["monto"] > 0
                    assert f["accion"]["moneda"] == resp["moneda"]

            # I6: mostrar False si y solo si no hay filas
            assert resp["mostrar"] is bool(filas)

            # I7: texto IA igual a O.texto_ia(resp)
            assert texto_ia(resp) == O.texto_ia(resp)

            # I8: con datos viejos, sobra y bancas nunca "bien"
            if calcular_frescura(db, u.id, HOY_R).datos_viejos:
                for f in filas:
                    if f["id"] in ("sobra", "bancas"):
                        assert f["estado"] != "bien"

        print(f"[INVARIANTS_R] personas=60 filas={total_filas}")
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)

