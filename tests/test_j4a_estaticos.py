# -*- coding: utf-8 -*-
"""
Pruebas estáticas de reglas únicas (TS.1, TS.2, TS.3 y TC.9 — fase_j4a_reglas_unicas).
Los topes de TS.1 y TS.2 son trinquetes: solo pueden bajar.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
ROUTERS_DIR = APP_DIR / "routers"

# Topes congelados (solo pueden bajar)
TOPE_FILA = 9
TOPE_SQL = 63

COLUMNAS_NATURALEZA = frozenset(
    {
        "es_cuota_hija",
        "es_padre_cuotas",
        "pago_resumen_vencimiento",
        "pago_origen_id",
        "movimiento_meta_id",
        "reintegro_de_id",
        "tipo_espejo",
    }
)

DUENOS_NATURALEZA = frozenset(
    {
        "app/services/definiciones_service.py",
        "app/services/transaccion_service.py",
        # Se separó de transaccion_service el 23/12/2026 (tope de 1.300 líneas); mismo código.
        "app/services/transaccion_de_grupo.py",
        # Se separaron el 30/12/2026 (tope de 1.300 líneas); mismo código.
        "app/services/espejos_reintegro_service.py",
        "app/services/cuotas_de_grupo.py",
        "app/services/cuotas_service.py",
        "app/services/pago_resumen_service.py",
        "app/services/pago_resumen_editar_service.py",  # la edición, separada de pago_resumen_service
        "app/services/fecha_pago_tarjeta_service.py",  # la fecha de lo pagado, separada de pago_resumen_service
        "app/services/compra_pagada_service.py",  # corrige los pagos al borrar una compra pagada (28/12/2026)
        "app/services/meta_service.py",
        "app/services/reintegro_service.py",
        "app/services/que_es_plata_service.py",
        "app/services/cobro_suscripcion_service.py",
        "app/services/suscripcion_service.py",
        "app/services/resumen_tarjeta_service.py",
    }
)

EXENTOS_ES_INVERSION = frozenset(
    {
        "app/services/definiciones_service.py",
        "app/routers/billeteras.py",
        "app/services/billetera_alta_service.py",
        "app/services/exportacion_datos_service.py",
    }
)


def _contar_metodo_c() -> tuple[list[tuple[str, int, str]], list[tuple[str, int, str]]]:
    """Recorre el AST de app/**/*.py fuera de models, schemas y dueños."""
    filas: list[tuple[str, int, str]] = []
    sqls: list[tuple[str, int, str]] = []
    for py_path in sorted(APP_DIR.rglob("*.py")):
        rel = py_path.relative_to(ROOT).as_posix()
        if rel.startswith("app/models/") or rel.startswith("app/schemas/"):
            continue
        if rel in DUENOS_NATURALEZA:
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in COLUMNAS_NATURALEZA:
                if isinstance(node.value, ast.Name) and node.value.id == "Transaccion":
                    sqls.append((rel, node.lineno, node.attr))
                else:
                    filas.append((rel, node.lineno, node.attr))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and node.args[1].value in COLUMNAS_NATURALEZA
            ):
                filas.append((rel, node.lineno, node.args[1].value))
    return filas, sqls


def test_ts1_metodo_c_topes_naturaleza() -> None:
    """TS.1: lecturas de fila <= TOPE_FILA y lecturas SQL <= 63."""
    filas, sqls = _contar_metodo_c()
    assert len(filas) <= TOPE_FILA, (
        f"FILA={len(filas)} supera TOPE_FILA={TOPE_FILA}: {filas}"
    )
    assert len(sqls) <= TOPE_SQL, (
        f"SQL={len(sqls)} supera TOPE_SQL={TOPE_SQL}: {len(sqls)}"
    )


def test_ts2_puerta_unica_es_inversion() -> None:
    """TS.2: cero atributos es_inversion fuera de models, schemas y archivos exentos."""
    hallazgos: list[tuple[str, int]] = []
    for py_path in sorted(APP_DIR.rglob("*.py")):
        rel = py_path.relative_to(ROOT).as_posix()
        if rel.startswith("app/models/") or rel.startswith("app/schemas/"):
            continue
        if rel in EXENTOS_ES_INVERSION:
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "es_inversion":
                hallazgos.append((rel, node.lineno))
    assert hallazgos == [], f"Lecturas directas de es_inversion: {hallazgos}"


def test_ts3_simbolos_definiciones_service() -> None:
    """TS.3: definiciones_service exporta las 8 puertas nuevas (import directo)."""
    from app.services.definiciones_service import (
        Naturaleza,
        cond_billetera_inversion,
        cond_billetera_operativa,
        es_billetera_de_inversion,
        es_devolucion_parte,
        es_espejo,
        ids_billeteras_inversion,
        naturaleza,
    )

    assert Naturaleza.EGRESO.value == "egreso"
    assert callable(naturaleza)
    assert callable(es_espejo)
    assert callable(es_devolucion_parte)
    assert callable(es_billetera_de_inversion)
    assert callable(ids_billeteras_inversion)
    assert callable(cond_billetera_operativa)
    assert callable(cond_billetera_inversion)


def test_tc9_idempotencia_operar_usa_commit_false() -> None:
    """TC.9: las 14 llamadas (V6: renovar y volvió del plazo fijo; 7.1 T1: deudas; 7.14 D1: división; 8.22 d: borrar una compra pagada) a idempotencia_service.ejecutar pasan operar=lambda con commit=False."""
    llamadas_encontradas = 0
    for py_path in sorted(ROUTERS_DIR.rglob("*.py")):
        rel = py_path.relative_to(ROOT).as_posix()
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr == "ejecutar"
                and isinstance(func.value, ast.Name)
                and func.value.id == "idempotencia_service"
            ):
                continue
            llamadas_encontradas += 1
            kw_operar = next((kw for kw in node.keywords if kw.arg == "operar"), None)
            assert kw_operar is not None, f"{rel}:L{node.lineno} sin operar="
            assert isinstance(kw_operar.value, ast.Lambda), (
                f"{rel}:L{node.lineno} operar no es lambda"
            )
            commits_encontrados = 0
            for sub in ast.walk(kw_operar.value):
                if isinstance(sub, ast.Call):
                    for kw in sub.keywords:
                        if kw.arg == "commit":
                            commits_encontrados += 1
                            assert (
                                isinstance(kw.value, ast.Constant)
                                and kw.value.value is False
                            ), (
                                f"{rel}:L{sub.lineno} pasa commit distinto de False"
                            )
            assert commits_encontrados >= 1, (
                f"{rel}:L{node.lineno} lambda operar no pasa commit=False"
            )
    assert llamadas_encontradas == 14, (
        f"Se esperaban 14 llamadas a idempotencia_service.ejecutar, hubo {llamadas_encontradas}"
    )
