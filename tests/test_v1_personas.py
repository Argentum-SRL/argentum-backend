# -*- coding: utf-8 -*-
"""tests/test_v1_personas.py — 12 personas fijas P1..P12 × grilla completa."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import re
import sqlite3
import uuid
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.models.billetera import Billetera
from app.models.cuota import Cuota
from app.models.expectativa_inflacion import ExpectativaInflacion
from app.models.grupo_cuotas import GrupoCuotas
from app.models.meta import EstadoMeta, Meta
from app.models.transaccion import MetodoPago, TipoTransaccion
from app.models.usuario import Moneda, Usuario
from app.routers.whatsapp.handlers_permitirse import armar_respuesta_permitirse
from app.services.permitirse_service import calcular_puede_permitirse
from tests.test_permitirse_personas_t1 import (
    CICLOS_CERRADOS,
    _agregar_tx,
    _cats,
    _crear_billetera,
    _crear_usuario,
    _seed_basico,
)

HOY_FIJO = date(2026, 11, 17)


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
        "app.services.permitirse_service",
        "app.services.fin_de_mes_service",
        "app.services.frescura_service",
        "app.services.compromisos_service",
        "app.services.ingreso_habitual_service",
        "app.services.definiciones_service",
        "app.services.pagos_proximos_service",
        "app.services.dolar_service",
        "app.services.cotizacion_reciente",
        "app.services.tools_service",
        "app.services.inflacion_esperada_service",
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

    _seed_basico(db)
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


def _cargar_ciclos_ars(
    db: Session,
    u: Usuario,
    bill: Billetera,
    cats: dict,
    ciclos: list[date],
    ingresos: list[Decimal] | None,
    gasto: Decimal,
    incluir_nov: bool = True,
) -> None:
    for idx, ini in enumerate(ciclos):
        if ingresos is not None:
            ing = ingresos[idx % len(ingresos)]
            _agregar_tx(
                db, u.id, bill.id, cats["Sueldo"], TipoTransaccion.INGRESO, Moneda.ARS,
                ing, ini,
            )
        _agregar_tx(
            db, u.id, bill.id, cats["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
            gasto, ini.replace(day=12),
        )
    if incluir_nov:
        if ingresos is not None:
            _agregar_tx(
                db, u.id, bill.id, cats["Sueldo"], TipoTransaccion.INGRESO, Moneda.ARS,
                ingresos[-1], date(2026, 11, 1),
            )
        _agregar_tx(
            db, u.id, bill.id, cats["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
            Decimal("50000"), date(2026, 11, 15),
        )


def _armar_12_personas(db: Session) -> list[tuple[str, Usuario, Decimal]]:
    c = _cats(db)
    out: list[tuple[str, Usuario, Decimal]] = []

    # P1: pesos con sueldo fijo y mucha plata
    u1 = _crear_usuario(db, "p1_v1@argentum.com", Moneda.ARS)
    b1 = _crear_billetera(db, u1.id, "Galicia", Moneda.ARS, Decimal("6000000"))
    _cargar_ciclos_ars(db, u1, b1, c, CICLOS_CERRADOS, [Decimal("2500000")], Decimal("800000"))
    out.append(("P1", u1, Decimal("800000")))

    # P2: pesos justo (gasta casi todo)
    u2 = _crear_usuario(db, "p2_v1@argentum.com", Moneda.ARS)
    b2 = _crear_billetera(db, u2.id, "Galicia", Moneda.ARS, Decimal("180000"))
    _cargar_ciclos_ars(db, u2, b2, c, CICLOS_CERRADOS, [Decimal("1000000")], Decimal("940000"))
    out.append(("P2", u2, Decimal("940000")))

    # P3: sueldo variable ±20%
    u3 = _crear_usuario(db, "p3_v1@argentum.com", Moneda.ARS)
    b3 = _crear_billetera(db, u3.id, "Galicia", Moneda.ARS, Decimal("900000"))
    _cargar_ciclos_ars(
        db,
        u3,
        b3,
        c,
        CICLOS_CERRADOS,
        [Decimal("960000"), Decimal("1440000")],
        Decimal("800000"),
    )
    out.append(("P3", u3, Decimal("800000")))

    # P4: cobra en dólares
    u4 = _crear_usuario(db, "p4_v1@argentum.com", Moneda.ARS)
    b4_usd = _crear_billetera(db, u4.id, "Caja USD", Moneda.USD, Decimal("5000"))
    b4_ars = _crear_billetera(db, u4.id, "Galicia", Moneda.ARS, Decimal("400000"))
    for ini in CICLOS_CERRADOS:
        _agregar_tx(
            db, u4.id, b4_usd.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.USD,
            Decimal("2200"), ini,
        )
        _agregar_tx(
            db, u4.id, b4_ars.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
            Decimal("1200000"), ini.replace(day=12),
        )
    _agregar_tx(
        db, u4.id, b4_usd.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.USD,
        Decimal("2200"), date(2026, 11, 1),
    )
    _agregar_tx(
        db, u4.id, b4_ars.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
        Decimal("100000"), date(2026, 11, 15),
    )
    out.append(("P4", u4, Decimal("1200000")))

    # P5: mixta
    u5 = _crear_usuario(db, "p5_v1@argentum.com", Moneda.ARS)
    b5_ars = _crear_billetera(db, u5.id, "Galicia", Moneda.ARS, Decimal("800000"))
    b5_usd = _crear_billetera(db, u5.id, "Caja USD", Moneda.USD, Decimal("2500"))
    for ini in CICLOS_CERRADOS:
        _agregar_tx(
            db, u5.id, b5_ars.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.ARS,
            Decimal("1600000"), ini,
        )
        _agregar_tx(
            db, u5.id, b5_ars.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
            Decimal("900000"), ini.replace(day=12),
        )
        _agregar_tx(
            db, u5.id, b5_usd.id, c["Delivery"], TipoTransaccion.EGRESO, Moneda.USD,
            Decimal("80"), ini.replace(day=18),
        )
    _agregar_tx(
        db, u5.id, b5_ars.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.ARS,
        Decimal("1600000"), date(2026, 11, 1),
    )
    _agregar_tx(
        db, u5.id, b5_ars.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
        Decimal("80000"), date(2026, 11, 15),
    )
    out.append(("P5", u5, Decimal("1000000")))

    # P6: solo guarda dólares
    u6 = _crear_usuario(db, "p6_v1@argentum.com", Moneda.ARS)
    b6_ars = _crear_billetera(db, u6.id, "Galicia", Moneda.ARS, Decimal("300000"))
    _crear_billetera(db, u6.id, "Efectivo USD", Moneda.USD, Decimal("6000"))
    _cargar_ciclos_ars(db, u6, b6_ars, c, CICLOS_CERRADOS, [Decimal("1500000")], Decimal("900000"))
    out.append(("P6", u6, Decimal("900000")))

    # P7: sin ingreso cargado
    u7 = _crear_usuario(db, "p7_v1@argentum.com", Moneda.ARS)
    b7 = _crear_billetera(db, u7.id, "Galicia", Moneda.ARS, Decimal("500000"))
    _cargar_ciclos_ars(db, u7, b7, c, CICLOS_CERRADOS, None, Decimal("600000"))
    out.append(("P7", u7, Decimal("600000")))

    # P8: un solo ciclo de historia
    u8 = _crear_usuario(db, "p8_v1@argentum.com", Moneda.ARS)
    b8 = _crear_billetera(db, u8.id, "Galicia", Moneda.ARS, Decimal("1500000"))
    _cargar_ciclos_ars(db, u8, b8, c, [date(2026, 10, 1)], [Decimal("1500000")], Decimal("700000"))
    out.append(("P8", u8, Decimal("700000")))

    # P9: datos viejos (último movimiento hace 40 días)
    u9 = _crear_usuario(db, "p9_v1@argentum.com", Moneda.ARS)
    b9 = _crear_billetera(db, u9.id, "Galicia", Moneda.ARS, Decimal("4000000"))
    _cargar_ciclos_ars(
        db,
        u9,
        b9,
        c,
        CICLOS_CERRADOS[:-1],
        [Decimal("2000000")],
        Decimal("600000"),
        incluir_nov=False,
    )
    _agregar_tx(
        db, u9.id, b9.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
        Decimal("100000"), HOY_FIJO - timedelta(days=40),
    )
    out.append(("P9", u9, Decimal("600000")))

    # P10: en rojo este ciclo
    u10 = _crear_usuario(db, "p10_v1@argentum.com", Moneda.ARS)
    b10 = _crear_billetera(db, u10.id, "Galicia", Moneda.ARS, Decimal("-180000"))
    _cargar_ciclos_ars(
        db,
        u10,
        b10,
        c,
        CICLOS_CERRADOS,
        [Decimal("900000")],
        Decimal("850000"),
        incluir_nov=False,
    )
    _agregar_tx(
        db, u10.id, b10.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
        Decimal("40000"), date(2026, 11, 14),
    )
    out.append(("P10", u10, Decimal("850000")))

    # P11: con 4 compras en cuotas que vencen en distintos meses
    u11 = _crear_usuario(db, "p11_v1@argentum.com", Moneda.ARS)
    b11 = _crear_billetera(db, u11.id, "Galicia", Moneda.ARS, Decimal("700000"))
    _cargar_ciclos_ars(db, u11, b11, c, CICLOS_CERRADOS, [Decimal("1800000")], Decimal("700000"))
    for idx_g, (plazo, cuo_m) in enumerate([(2, 50000), (4, 60000), (8, 70000), (12, 80000)]):
        f_comp = date(2026, 10, 5 + idx_g)
        txp = _agregar_tx(
            db, u11.id, b11.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.ARS,
            Decimal(str(plazo * cuo_m)), f_comp, metodo=MetodoPago.CREDITO,
        )
        db.flush()
        grp = GrupoCuotas(
            id=uuid4(),
            usuario_id=u11.id,
            transaccion_padre_id=txp.id,
            descripcion=f"Compra_{idx_g}",
            monto_total=Decimal(str(plazo * cuo_m)),
            total_financiado=Decimal(str(plazo * cuo_m)),
            moneda=Moneda.ARS,
            cantidad_cuotas=plazo,
            tasa_interes=Decimal("0"),
            tiene_interes=False,
        )
        db.add(grp)
        db.flush()
        for k in range(1, plazo + 1):
            db.add(
                Cuota(
                    id=uuid4(),
                    grupo_id=grp.id,
                    transaccion_id=txp.id,
                    numero_cuota=k,
                    monto_proyectado=Decimal(str(cuo_m)),
                    fecha_vencimiento=HOY_FIJO + timedelta(days=30 * k),
                    pagada=False,
                )
            )
    out.append(("P11", u11, Decimal("700000")))

    # P12: con metas e inversiones grandes
    u12 = _crear_usuario(db, "p12_v1@argentum.com", Moneda.ARS)
    b12 = _crear_billetera(db, u12.id, "Galicia", Moneda.ARS, Decimal("250000"))
    _crear_billetera(db, u12.id, "FondoComun", Moneda.ARS, Decimal("3000000"), es_inversion=True)
    db.add(
        Meta(
            id=uuid4(),
            usuario_id=u12.id,
            nombre="MetaAuto",
            monto_objetivo=Decimal("5000000"),
            monto_actual=Decimal("1500000"),
            moneda=Moneda.ARS,
            estado=EstadoMeta.ACTIVA,
        )
    )
    _cargar_ciclos_ars(db, u12, b12, c, CICLOS_CERRADOS, [Decimal("1200000")], Decimal("900000"))
    out.append(("P12", u12, Decimal("900000")))

    db.commit()
    return out


def armar_grilla_consultas(gasto_tipico: Decimal) -> list[dict]:
    consultas: list[dict] = []
    for pct in (10, 50, 100, 200, 1000):
        precio = (gasto_tipico * Decimal(pct) / Decimal("100")).quantize(Decimal("1"))
        consultas.append({
            "etiqueta": f"contado {pct}% (${int(precio)})",
            "precio": precio,
            "modo": "contado",
            "cantidad_cuotas": 1,
            "tiene_interes": False,
            "tna": None,
            "moneda": "ARS",
        })
    for plazo in (3, 6, 12, 18, 24):
        for pct in (100, 300):
            precio = (gasto_tipico * Decimal(pct) / Decimal("100")).quantize(Decimal("1"))
            for tiene_int, tna in ((False, None), (True, Decimal("80"))):
                etq_int = "TNA 80%" if tiene_int else "sin interés"
                consultas.append({
                    "etiqueta": f"{plazo}c {etq_int} {pct}% (${int(precio)})",
                    "precio": precio,
                    "modo": "cuotas",
                    "cantidad_cuotas": plazo,
                    "tiene_interes": tiene_int,
                    "tna": tna,
                    "moneda": "ARS",
                })
    for pct in (5, 20, 60):
        precio = (gasto_tipico * Decimal(pct) / Decimal("100")).quantize(Decimal("1"))
        consultas.append({
            "etiqueta": f"mensual {pct}% (${int(precio)})",
            "precio": precio,
            "modo": "mensual",
            "cantidad_cuotas": 1,
            "tiene_interes": False,
            "tna": None,
            "moneda": "ARS",
        })
    for usd in (100, 1000):
        consultas.append({
            "etiqueta": f"contado US${usd}",
            "precio": Decimal(str(usd)),
            "modo": "contado",
            "cantidad_cuotas": 1,
            "tiene_interes": False,
            "tna": None,
            "moneda": "USD",
        })
    return consultas


def ejecutar_bateria_personas(db: Session) -> list[dict]:
    personas = _armar_12_personas(db)
    registros: list[dict] = []

    for nombre, u, gasto_tip in personas:
        for q in armar_grilla_consultas(gasto_tip):
            res = calcular_puede_permitirse(
                user_id=u.id,
                precio_total=q["precio"],
                modo=q["modo"],
                cantidad_cuotas=q["cantidad_cuotas"],
                tiene_interes=q["tiene_interes"],
                tna=q["tna"],
                db=db,
                hoy=HOY_FIJO,
                moneda=q["moneda"],
            )
            wpp = armar_respuesta_permitirse(
                res,
                {
                    "modo": q["modo"],
                    "cantidad_cuotas": q["cantidad_cuotas"],
                    "nota_interes": False,
                    "moneda": q["moneda"],
                },
            )
            registros.append({
                "persona": nombre,
                "consulta": q["etiqueta"],
                "modo": q["modo"],
                "resultado": res["resultado"],
                "motivo": res.get("motivo"),
                "wpp": wpp,
                "res": res,
            })
    return registros


def test_v1_personas_12_perfiles(db: Session):
    registros = ejecutar_bateria_personas(db)
    assert len(registros) == 12 * 30

    for item in registros:
        p = item["persona"]
        res = item["resultado"]
        motivo = item["motivo"]
        wpp = item["wpp"]

        assert not re.search(r"-\s*(?:US)?\$|(?:US)?\$\s*-", wpp), f"{p}: negativo en {wpp}"

        if p in ("P7", "P8", "P9"):
            assert res != "bien", f"{p} ({item['consulta']}) dio 'bien'"
        if p == "P10" and item["modo"] == "contado":
            assert res != "bien"
            assert "Este mes ya te faltan" in wpp, f"P10: {wpp}"
        if p == "P4":
            assert motivo != "sin_ingreso", f"P4 sin_ingreso en {item['consulta']}"
        if p == "P1" and item["consulta"].startswith("contado 10%"):
            assert res == "bien", f"P1 10% dio {res}"
        if p == "P12":
            for prohibido in ("FondoComun", "MetaAuto"):
                assert prohibido not in wpp, f"P12 nombró {prohibido}: {wpp}"

    print("=== RESPUESTA PERSONAS V1 ===")
    for item in registros:
        print(
            f"Persona: {item['persona']} | Consulta: {item['consulta']} "
            f"| Resultado: {item['resultado']}"
        )
        print(item["wpp"])
        print()
    print("=== FIN RESPUESTA PERSONAS V1 ===")
