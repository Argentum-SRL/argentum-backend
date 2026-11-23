# -*- coding: utf-8 -*-
"""tests/test_v1_contado_monotono.py — TC1..TC3 sobre monotonía de evaluar_contado."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import random
import sqlite3
import uuid

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.services.permitirse_evaluacion import ORDEN_RESULTADOS
from app.services.permitirse_service import evaluar_contado, recolectar
from tests.test_permitirse_bateria_t1 import _armar_persona, _seed_catalogo

HOY_FIJO = date(2026, 11, 17)


def _finales_caso_idx_13() -> tuple[tuple[Decimal, ...], Decimal, Decimal]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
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

    types.Uuid.bind_processor = _safe_uuid
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    try:
        import app.models
        _ = app.models
        Base.metadata.create_all(bind=engine)
        session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        db = session_cls()
        try:
            cats = _seed_catalogo(db)
            rng = random.Random(2027)
            u_13 = None
            for idx in range(14):
                u_i = _armar_persona(db, rng, idx, cats)
                datos_i = recolectar(db, u_i, hoy=HOY_FIJO)
                if idx == 13:
                    u_13 = datos_i
                    break
                for _ in range(25):
                    mon_q = rng.choice(["ARS", "USD"])
                    if mon_q == "USD":
                        rng.choice([25, 90, 300, 900, 2200])
                    else:
                        rng.choice([15000, 80000, 250000, 900000, 3500000])
                    modo_q = rng.choice(["contado", "cuotas", "mensual"])
                    if modo_q == "cuotas":
                        rng.randint(1, 24)
                    tiene_i = (modo_q == "cuotas") and (rng.random() < 0.4)
                    if tiene_i:
                        rng.choice([40, 80, 120])
                    if modo_q != "cuotas":
                        rng.randint(2, 12)
            assert u_13 is not None
            dolares_dia = u_13.dolares_en_pesos if u_13.usa_dolares else Decimal("0.00")
            libre_c = u_13.libre + dolares_dia
            finales_c = tuple(f + dolares_dia for f in u_13.finales)
            return finales_c, libre_c, u_13.ahorros_total
        finally:
            db.close()
            Base.metadata.drop_all(bind=engine)
    finally:
        types.Uuid.bind_processor = orig_uuid
        if not had_sqlite:
            if (
                hasattr(JSONB, "_compiler_dispatcher")
                and hasattr(JSONB._compiler_dispatcher, "specs")
            ):
                JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def test_tc1_caso_idx_13_exacto():
    finales_c, libre_c, ahorros = _finales_caso_idx_13()
    assert libre_c == Decimal("80000.00")
    assert ahorros == Decimal("100000.00")

    res_80, _, _, _ = evaluar_contado(
        Decimal("80000"), libre_c, finales_c, ahorros
    )
    res_160, _, _, _ = evaluar_contado(
        Decimal("160000"), libre_c, finales_c, ahorros
    )
    assert res_80 == "no_alcanza"
    assert res_160 == "no_alcanza"
    assert ORDEN_RESULTADOS[res_160] <= ORDEN_RESULTADOS[res_80]
    print(f"[TC1 idx=13] res_80={res_80} res_160={res_160} libre={libre_c} ah={ahorros}")


def test_tc2_barrido_monotono_20000():
    rng = random.Random(2311)
    factores = (
        Decimal("1.01"),
        Decimal("1.5"),
        Decimal("2"),
        Decimal("10"),
    )
    comparaciones = 0
    for _ in range(20000):
        precio = Decimal(str(rng.randint(100, 1500000)))
        libre = Decimal(str(rng.randint(-200000, 1000000)))
        cant_fin = rng.randint(0, 6)
        if cant_fin == 0:
            finales = None
        else:
            finales = tuple(Decimal(str(rng.randint(-400000, 1200000))) for _ in range(cant_fin))
        ahorros = Decimal(str(rng.randint(0, 1000000)))

        res_base, _, _, falta_base = evaluar_contado(precio, libre, finales, ahorros)
        ord_base = ORDEN_RESULTADOS[res_base]
        for k in factores:
            comparaciones += 1
            precio_k = (precio * k).quantize(Decimal("0.01"))
            res_k, _, _, falta_k = evaluar_contado(precio_k, libre, finales, ahorros)
            ord_k = ORDEN_RESULTADOS[res_k]
            assert ord_k <= ord_base, (
                f"Monotonía rota: p={precio} k={k} libre={libre} finales={finales} "
                f"ah={ahorros} base=({res_base},{falta_base}) caro=({res_k},{falta_k})"
            )
            if res_k == res_base:
                assert falta_k >= falta_base, (
                    f"Falta menor: p={precio} k={k} base={falta_base} caro={falta_k}"
                )
    print(f"[TC2] combinaciones=20000 comparaciones={comparaciones} fallos=0")


def test_tc3_valores_nuevos_exactos():
    finales_3 = (Decimal("250000"), Decimal("200000"), Decimal("180000"))
    libre_300 = Decimal("300000")
    ahorros_500 = Decimal("500000")

    res_350, veces_350, n_350, falta_350 = evaluar_contado(
        Decimal("350000"), libre_300, finales_3, ahorros_500
    )
    assert res_350 == "ahorros"
    assert veces_350 == 3
    assert n_350 == 3
    assert falta_350 == Decimal("150000.00")

    res_900, veces_900, n_900, falta_900 = evaluar_contado(
        Decimal("900000"), libre_300, finales_3, ahorros_500
    )
    assert res_900 == "no_alcanza"
    assert veces_900 == 3
    assert n_900 == 3
    assert falta_900 == Decimal("200000.00")
    print(f"[TC3] 350k=({res_350},{falta_350}) 900k=({res_900},{falta_900})")
