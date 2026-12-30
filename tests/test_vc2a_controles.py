"""Controles estáticos AST de reglas de cuentas (Parte T — fase_vc2a_plata_para_gastar)."""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"

EXCLUIDOS_T1 = frozenset(
    {
        "app/core/union_cuentas.py",
        "app/models/eventos_cuentas.py",
        "app/services/cuentas_service.py",
    }
)

PERMITIDOS_ES_INVERSION_ARCHIVOS = frozenset(
    {
        "app/services/definiciones_service.py",
        "app/services/exportacion_datos_service.py",
        "app/services/billetera_alta_service.py",
        "app/routers/billeteras.py",
    }
)

# Lista exacta archivo:línea de lecturas en app/routers/whatsapp (vacía desde fase_vc4a)
WHATSAPP_ES_INVERSION_EXACTO = frozenset()


def _iterar_archivos_app():
    """Recorre todos los .py de app/ ordenados con su ruta relativa POSIX."""
    for py_path in sorted(APP_DIR.rglob("*.py")):
        yield py_path, py_path.relative_to(ROOT).as_posix()


def _es_lectura_es_inversion(node: ast.AST) -> bool:
    """Detecta atributos .es_inversion y llamadas getattr(..., 'es_inversion', ...)."""
    if isinstance(node, ast.Attribute) and node.attr == "es_inversion":
        return True
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "es_inversion"
    ):
        return True
    return False


def test_t1_lecturas_es_inversion_por_ast():
    """T.1: nadie lee es_inversion fuera de las puertas y excepciones taxativas."""
    no_permitidos: list[tuple[str, int]] = []
    hallazgos_wpp: set[tuple[str, int]] = set()
    funcs_def_service: set[str] = set()

    for py_path, rel in _iterar_archivos_app():
        if rel.startswith("app/models/") or rel in EXCLUIDOS_T1:
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)

        # Mapear línea -> función para verificar que en definiciones_service solo la lea
        # es_billetera_de_inversion.
        fn_por_linea: dict[int, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", node.lineno)
                for ln in range(node.lineno, end + 1):
                    fn_por_linea[ln] = node.name

        for node in ast.walk(tree):
            if not _es_lectura_es_inversion(node):
                continue
            ln = getattr(node, "lineno", 0)
            if rel.startswith("app/routers/whatsapp/"):
                hallazgos_wpp.add((rel, ln))
            elif rel == "app/services/definiciones_service.py":
                funcs_def_service.add(fn_por_linea.get(ln, "<modulo>"))
            elif rel not in PERMITIDOS_ES_INVERSION_ARCHIVOS:
                no_permitidos.append((rel, ln))

    assert no_permitidos == [], (
        f"Lecturas no permitidas de es_inversion: {no_permitidos}"
    )
    assert funcs_def_service == {"es_billetera_de_inversion"}, (
        f"En definiciones_service solo es_billetera_de_inversion puede leer "
        f"es_inversion; encontrado en: {funcs_def_service}"
    )
    assert hallazgos_wpp == WHATSAPP_ES_INVERSION_EXACTO, (
        f"Lecturas en app/routers/whatsapp cambiaron: {hallazgos_wpp}"
    )


def _contar_llamadas_en_app(nombre_funcion: str) -> dict[str, int]:
    """Cuenta llamadas AST a nombre_funcion() por archivo en app/."""
    conteo: Counter[str] = Counter()
    for py_path, rel in _iterar_archivos_app():
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fname = None
            if isinstance(node.func, ast.Name):
                fname = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fname = node.func.attr
            if fname == nombre_funcion:
                conteo[rel] += 1
    return dict(sorted(conteo.items()))


def test_t2_llamadas_exactas_a_reglas_de_cuentas():
    """T.2: mapa exacto archivo -> cantidad de llamadas a cada regla de cuenta."""
    esperado_operativa = {
        "app/routers/whatsapp/db_lookups.py": 1,
        "app/services/analisis_filtros_service.py": 1,
        "app/services/definiciones_service.py": 2,
        "app/services/pregunta_saldo_service.py": 1,
        "app/services/que_es_plata_service.py": 1,
    }
    esperado_plata_sql = {
        "app/services/aviso_fin_de_mes_service.py": 1,
        "app/services/cobros_esperados_service.py": 1,
        "app/services/consejos_extra_datos.py": 1,
        "app/services/contrato_numero_service.py": 1,
        "app/services/fin_de_mes_service.py": 1,
        "app/services/pagos_proximos_service.py": 1,
    }
    esperado_auto_sql = {
        "app/services/cuentas_service.py": 1,
        # 7.14 D2: la cuenta donde se anota lo que otro pagó por mí en un grupo.
        "app/services/division/anotar_cuentas.py": 1,
        "app/services/pago_resumen_service.py": 1,
    }
    esperado_plata_mem = {
        "app/services/contexto_financiero_service.py": 1,
        "app/services/dashboard_service.py": 1,
    }

    assert _contar_llamadas_en_app("cond_billetera_operativa") == esperado_operativa
    assert _contar_llamadas_en_app("cond_plata_para_gastar") == esperado_plata_sql
    assert _contar_llamadas_en_app("cond_cuenta_automatica") == esperado_auto_sql
    assert _contar_llamadas_en_app("es_plata_para_gastar") == esperado_plata_mem
