# -*- coding: utf-8 -*-
"""tests/test_v1_oraculo.py — Comparación masiva contra oraculo_herramientas (O1 a O6)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import random
import sqlite3
import uuid
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.main import app
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.expectativa_inflacion import ExpectativaInflacion
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services.conveniencia_motor import resolver_conveniencia
from app.services.conveniencia_service import (
    comparar_cuotas_contado,
    textos_conveniencia,
)
from app.services.permitirse_evaluacion import (
    evaluar_cuotas_cuentas,
    evaluar_mensual_cuentas,
    meses_para_juntar,
    piso_por_contado,
    plata_de_cuentas,
    sobrante_prudente,
)
from app.services.tools_service import calcular_plan_cuotas
from app.utils.fecha import TZ_ARGENTINA
import tests.oraculo_herramientas as O

HOY_FIJO = date(2026, 11, 17)
FUENTE_REM = "la inflación que se espera"
CUOTAS_POSIBLES = list(range(1, 25)) + [30, 36, 48, 60, 120]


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
    monkeypatch.setattr(limiter, "enabled", False)

    for mod in (
        "app.utils.fecha",
        "app.services.tools_service",
        "app.services.inflacion_esperada_service",
        "app.services.conveniencia_motor",
        "app.services.cotizacion_reciente",
        "app.services.dolar_service",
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


@pytest.fixture(name="client")
def client_fixture(db: Session):
    usuario = Usuario(
        id=uuid4(),
        email="oraculo_v1@argentum.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=datetime(2026, 3, 1, 10, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(usuario)
    db.commit()

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: usuario
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _rand_dec(rng: random.Random, minimo: int, maximo: int) -> Decimal:
    centavos = rng.randint(minimo * 100, maximo * 100)
    return Decimal(centavos) / Decimal("100")


def _reportar(nombre: str, total: int, diffs: list[str]) -> None:
    print(f"[{nombre}] probados={total} diferencias={len(diffs)}")
    for d in diffs[:10]:
        print(f"  DIFF {d}")
    assert not diffs, f"{nombre}: {len(diffs)} diferencias sobre {total}"


def test_o1_comparar_y_textos():
    rng = random.Random(2026)
    diffs: list[str] = []
    casos = 20000

    for idx in range(casos):
        contado = _rand_dec(rng, 1000, 50000000)
        cant = rng.choice(CUOTAS_POSIBLES)
        factor = Decimal(rng.randint(50, 200)) / Decimal("100")
        cuota = ((contado * factor) / Decimal(cant)).quantize(Decimal("0.01"))
        largo_inf = rng.randint(1, cant)
        inflacion = [
            Decimal(rng.randint(0, 1500)) / Decimal("100") for _ in range(largo_inf)
        ]

        app_comp = comparar_cuotas_contado(contado, cant, cuota, inflacion)
        ora_comp = O.comparar(contado, cant, cuota, inflacion)

        app_txt = textos_conveniencia(
            app_comp["resultado"],
            cant,
            cuota,
            app_comp["total"],
            app_comp["extra"],
            app_comp["extra_pct"],
            app_comp["vp"],
            FUENTE_REM,
        )
        ora_txt = O.textos_conveniencia(
            ora_comp["resultado"],
            cant,
            cuota,
            ora_comp["total"],
            ora_comp["extra"],
            ora_comp["extra_pct"],
            ora_comp["vp"],
            FUENTE_REM,
        )

        claves = ("total", "vp", "extra", "extra_pct", "resultado", "diferencia_real")
        if any(app_comp[k] != ora_comp[k] for k in claves) or any(
            app_txt[k] != ora_txt[k] for k in ("titulo", "linea_2", "linea_3")
        ):
            diffs.append(
                f"#{idx} contado={contado} n={cant} cuota={cuota} inf={inflacion[:3]} "
                f"app={app_comp} ora={ora_comp} app_txt={app_txt} ora_txt={ora_txt}"
            )

    _reportar("O1 comparar_cuotas_contado", casos, diffs)


def test_o2_plan_frances():
    rng = random.Random(2026)
    diffs: list[str] = []
    casos = 5000

    for idx in range(casos):
        precio = _rand_dec(rng, 1000, 50000000)
        cant = rng.randint(1, 60)
        tna = Decimal(rng.randint(1, 30000)) / Decimal("100")

        app_cuota = calcular_plan_cuotas(precio=precio, cantidad=cant, tna=tna).monto_cuota
        ora_cuota = O.cuota_francesa(precio, cant, tna)
        if app_cuota != ora_cuota:
            diffs.append(
                f"#{idx} precio={precio} n={cant} tna={tna} "
                f"app={app_cuota} ora={ora_cuota}"
            )

    _reportar("O2 plan_frances", casos, diffs)


def test_o3_web_cinco_formas(client: TestClient):
    rng = random.Random(2026)
    diffs: list[str] = []
    casos = 5000

    for idx in range(casos):
        modo = idx % 5
        contado = _rand_dec(rng, 1000, 10000000)
        cant = rng.choice(CUOTAS_POSIBLES)
        inf = Decimal(rng.randint(0, 1500)) / Decimal("100")

        payload: dict = {
            "precio_contado": float(contado),
            "cantidad_cuotas": cant,
            "inflacion_mensual": float(inf),
        }
        ora_kw: dict = {
            "precio_contado": float(contado),
            "cantidad": cant,
            "inflacion": [float(inf)],
            "fuente_texto": "la inflación que pusiste",
        }

        if modo == 0:
            cuota = _rand_dec(rng, 100, 1000000)
            payload["valor_cuota"] = float(cuota)
            ora_kw["valor_cuota"] = float(cuota)
        elif modo == 1:
            payload["sin_interes"] = True
            ora_kw["sin_interes"] = True
        elif modo == 2:
            total_c = _rand_dec(rng, 1000, 15000000)
            payload["sin_interes"] = True
            payload["precio_total_cuotas"] = float(total_c)
            ora_kw["sin_interes"] = True
            ora_kw["precio_total_cuotas"] = float(total_c)
        elif modo == 3:
            tna = Decimal(rng.randint(10, 25000)) / Decimal("100")
            payload["tiene_interes"] = True
            payload["tna"] = float(tna)
            ora_kw["tna"] = float(tna)
        else:
            total_c = _rand_dec(rng, 1000, 15000000)
            payload["tiene_interes"] = False
            payload["precio_total_cuotas"] = float(total_c)
            ora_kw["precio_total_cuotas"] = float(total_c)

        resp = client.post("/api/v1/tools/installment-convenience", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        ora = O.conveniencia_completa(**ora_kw)

        ok = (
            data["resultado"] == ora["resultado"]
            and data["extra_pct"] == ora["extra_pct"]
            and Decimal(str(data["costo_real_cuotas"])) == ora["vp"]
            and data["titulo"] == ora["textos"]["titulo"]
            and data["linea_2"] == ora["textos"]["linea_2"]
            and data["linea_3"] == ora["textos"]["linea_3"]
        )
        if not ok:
            diffs.append(
                f"#{idx} modo={modo} payload={payload} data={data} ora={ora}"
            )

    _reportar("O3 web_cinco_formas", casos, diffs)


def test_o4_plata_invertida(client: TestClient):
    rng = random.Random(2026)
    diffs: list[str] = []
    casos = 5000

    for idx in range(casos):
        contado = _rand_dec(rng, 1000, 10000000)
        cant = rng.randint(2, 24)
        factor = Decimal(rng.randint(80, 180)) / Decimal("100")
        cuota = ((contado * factor) / Decimal(cant)).quantize(Decimal("0.01"))
        inf = Decimal(rng.randint(0, 1500)) / Decimal("100")
        tna_bill = Decimal(rng.randint(500, 12000)) / Decimal("100")

        payload = {
            "precio_contado": float(contado),
            "cantidad_cuotas": cant,
            "valor_cuota": float(cuota),
            "inflacion_mensual": float(inf),
            "tna_billetera_inversion": float(tna_bill),
        }
        resp = client.post("/api/v1/tools/installment-convenience", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        ora = O.con_billetera(
            float(contado),
            cant,
            float(cuota),
            float(tna_bill),
            [float(inf)],
        )

        diff_saldo = abs(
            Decimal(str(data["saldo_final_inversion"])) - ora["saldo_final_inversion"]
        )
        diff_rem = abs(
            Decimal(str(data["remanente_vpn"])) - ora["remanente_vpn"]
        )
        linea_esp = O.linea_billetera(data["remanente_vpn"])
        if (
            data["resultado"] != ora["resultado"]
            or diff_saldo > Decimal("0.01")
            or diff_rem > Decimal("0.01")
            or data.get("linea_billetera") != linea_esp
        ):
            diffs.append(
                f"#{idx} payload={payload} data={data} ora={ora} esp={linea_esp}"
            )

    _reportar("O4 plata_invertida", casos, diffs)


def test_o5_dolares_resolver_conveniencia(db: Session):
    rng = random.Random(2026)
    diffs: list[str] = []
    casos = 5000
    combos = [
        ("ARS", "ARS"),
        ("USD", "ARS"),
        ("ARS", "USD"),
        ("USD", "USD"),
    ]

    cot = CotizacionDolar(
        fecha=HOY_FIJO,
        tipo="oficial",
        compra=Decimal("1400.00"),
        venta=Decimal("1450.00"),
        promedio=Decimal("1425.00"),
        fecha_registro=datetime(2026, 11, 17, 10, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(cot)
    db.commit()

    for idx in range(casos):
        mon_cont, mon_cuo = combos[idx % 4]
        venta = _rand_dec(rng, 900, 2000)
        cot.venta = venta
        db.commit()

        contado = (
            _rand_dec(rng, 100, 10000)
            if mon_cont == "USD"
            else _rand_dec(rng, 50000, 10000000)
        )
        cant = rng.choice(CUOTAS_POSIBLES)
        cuota = (
            _rand_dec(rng, 10, 2000)
            if mon_cuo == "USD"
            else _rand_dec(rng, 5000, 1000000)
        )
        modo = idx % 3

        entrada: dict = {
            "precio_contado": float(contado),
            "cantidad_cuotas": cant,
            "moneda_contado": mon_cont,
            "moneda_cuotas": mon_cuo,
        }
        ora_kw: dict = {
            "precio_contado": float(contado),
            "cantidad": cant,
            "inflacion": [2.0],
            "fuente_texto": FUENTE_REM,
            "moneda_contado": mon_cont,
            "moneda_cuotas": mon_cuo,
            "venta": float(venta),
        }

        if modo == 0:
            entrada["valor_cuota"] = float(cuota)
            ora_kw["valor_cuota"] = float(cuota)
        elif modo == 1:
            entrada["sin_interes"] = True
            ora_kw["sin_interes"] = True
        else:
            tna = Decimal(rng.randint(10, 20000)) / Decimal("100")
            entrada["tiene_interes"] = True
            entrada["tna"] = float(tna)
            ora_kw["tna"] = float(tna)

        app_res = resolver_conveniencia(db, HOY_FIJO, entrada)
        ora = O.conveniencia_completa(**ora_kw)

        ok = (
            Decimal(str(app_res["contado_usado"])) == ora["contado_usado"]
            and Decimal(str(app_res["valor_cuota"])) == ora["valor_cuota"]
            and Decimal(str(app_res["precio_total_cuotas_nominal"])) == ora["total"]
            and Decimal(str(app_res["costo_real_cuotas"])) == ora["vp"]
            and Decimal(str(app_res["extra"])) == ora["extra"]
            and app_res["extra_pct"] == ora["extra_pct"]
            and app_res["resultado"] == ora["resultado"]
            and app_res["titulo"] == ora["textos"]["titulo"]
            and app_res["linea_2"] == ora["textos"]["linea_2"]
            and app_res["linea_3"] == ora["textos"]["linea_3"]
            and app_res["linea_cotizacion"] == ora["textos"]["linea_cotizacion"]
        )
        if not ok:
            diffs.append(
                f"#{idx} entrada={entrada} venta={venta} app={app_res} ora={ora}"
            )

    _reportar("O5 dolares", casos, diffs)


def test_o6_funciones_puras_permitirse():
    rng = random.Random(2026)
    diffs_eval_cuotas: list[str] = []
    diffs_eval_mensual: list[str] = []
    diffs_sobrante: list[str] = []
    diffs_plata: list[str] = []
    diffs_meses: list[str] = []
    casos = 20000

    for idx in range(casos):
        n_c = rng.randint(1, 24)
        cuotas = [_rand_dec(rng, 1000, 500000) for _ in range(n_c)]
        n_m = rng.randint(0, 24)
        margenes = [_rand_dec(rng, -200000, 800000) for _ in range(n_m)]
        colchon = None if rng.random() < 0.2 else _rand_dec(rng, 0, 300000)
        b_val = _rand_dec(rng, 0, 2000000)
        ahorros = _rand_dec(rng, 0, 5000000)

        a_c = evaluar_cuotas_cuentas(cuotas, margenes, colchon, b_val, ahorros)
        o_c = O.evaluar_cuotas_cuentas(cuotas, margenes, colchon, b_val, ahorros)
        if any(a_c[k] != o_c[k] for k in o_c):
            diffs_eval_cuotas.append(f"#{idx} app={a_c} ora={o_c}")

        precio_m = _rand_dec(rng, 1000, 600000)
        m_12 = [_rand_dec(rng, -200000, 800000) for _ in range(12)]
        a_m = evaluar_mensual_cuentas(precio_m, m_12, colchon, b_val, ahorros)
        o_m = O.evaluar_mensual_cuentas(precio_m, m_12, colchon, b_val, ahorros)
        if any(a_m[k] != o_m[k] for k in o_m):
            diffs_eval_mensual.append(f"#{idx} app={a_m} ora={o_m}")

        n_net = rng.randint(0, 10)
        netos = [_rand_dec(rng, -500000, 1500000) for _ in range(n_net)]
        if sobrante_prudente(netos) != O.sobrante_prudente(netos):
            diffs_sobrante.append(f"#{idx} netos={netos}")

        n_fin = rng.randint(0, 6)
        finales = tuple(_rand_dec(rng, -300000, 1500000) for _ in range(n_fin))
        libre = _rand_dec(rng, -300000, 1500000)
        usd_ars = _rand_dec(rng, 0, 1000000)
        if plata_de_cuentas(finales, libre, usd_ars) != O.plata_de_cuentas(
            finales, libre, usd_ars
        ):
            diffs_plata.append(f"#{idx} finales={finales}")

        falta = _rand_dec(rng, 0, 5000000)
        sob = None if rng.random() < 0.2 else _rand_dec(rng, -10000, 500000)
        if meses_para_juntar(falta, sob) != O.meses_para_juntar(falta, sob):
            diffs_meses.append(f"#{idx} falta={falta} sob={sob}")

    diffs_piso: list[str] = []
    estados = ("bien", "justo", "ahorros", "no_alcanza")
    for r_cuo in estados:
        for r_con in estados:
            for ti in (False, True):
                if piso_por_contado(r_cuo, r_con, ti) != O.piso_por_contado(
                    r_cuo, r_con, ti
                ):
                    diffs_piso.append(f"{r_cuo} {r_con} {ti}")

    _reportar("O6 evaluar_cuotas_cuentas", casos, diffs_eval_cuotas)
    _reportar("O6 evaluar_mensual_cuentas", casos, diffs_eval_mensual)
    _reportar("O6 sobrante_prudente", casos, diffs_sobrante)
    _reportar("O6 plata_de_cuentas", casos, diffs_plata)
    _reportar("O6 meses_para_juntar", casos, diffs_meses)
    _reportar("O6 piso_por_contado", 32, diffs_piso)
