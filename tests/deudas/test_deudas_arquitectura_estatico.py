"""
7.1 T0 — Reglas de carpetas e imports del módulo de deudas (control estático con AST).

- A1: todo lo de deudas usa imports absolutos desde app (nada de "from .x").
- A2: dirección única routers → services → models: app/services/deudas no importa routers,
  fastapi ni starlette; app/models/deuda.py solo importa de app.core y app.models;
  app/schemas/deudas.py no importa services ni routers.
- A3: el resto de la app lee deudas solo por la puerta pública (P5): fuera de
  app/services/deudas, app/routers/deudas.py y app/routers/whatsapp/deudas_*.py nadie importa
  un módulo interno (app.services.deudas.<algo>) ni un nombre que no esté en __all__.
- A4: cada módulo de app/services/deudas tiene como mucho 400 líneas (módulos chicos, uno
  por responsabilidad; el tope general de 1.300 sigue para todo).
"""
from __future__ import annotations

import ast
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
APP = RAIZ / "app"
PAQUETE = APP / "services" / "deudas"
MODELO = APP / "models" / "deuda.py"
ESQUEMAS = APP / "schemas" / "deudas.py"
ROUTERS_PROPIOS = {
    "app/routers/deudas.py",
    "app/routers/whatsapp/deudas_wpp.py",
    "app/routers/whatsapp/deudas_acciones_wpp.py",
    "app/routers/whatsapp/deudas_reparto_wpp.py",
    "app/routers/whatsapp/deudas_cobro_wpp.py",
    "app/routers/whatsapp/deudas_preguntas_wpp.py",
    "app/routers/whatsapp/deudas_salida_wpp.py",
}
TOPE_LINEAS_MODULO = 400


def _rel(ruta: Path) -> str:
    return ruta.relative_to(RAIZ).as_posix()


def _archivos_deudas() -> list[Path]:
    propios = [RAIZ / r for r in ROUTERS_PROPIOS]
    return sorted(
        [p for p in PAQUETE.rglob("*.py")] + [MODELO, ESQUEMAS] + [p for p in propios if p.exists()]
    )


def _imports(ruta: Path) -> list[tuple[int, str, list[str], int]]:
    """(línea, módulo, nombres, nivel) de cada import del archivo."""
    arbol = ast.parse(ruta.read_text(encoding="utf-8"), filename=str(ruta))
    salida = []
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.ImportFrom):
            salida.append((nodo.lineno, nodo.module or "", [a.name for a in nodo.names], nodo.level))
        elif isinstance(nodo, ast.Import):
            for alias in nodo.names:
                salida.append((nodo.lineno, alias.name, [], 0))
    return salida


def _publicos() -> set[str]:
    arbol = ast.parse((PAQUETE / "__init__.py").read_text(encoding="utf-8"))
    for nodo in arbol.body:
        if isinstance(nodo, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in nodo.targets
        ):
            return {elt.value for elt in nodo.value.elts}
    return set()


def test_a1_imports_absolutos():
    """A1: ningún import relativo en el código de deudas."""
    hallazgos = [
        f"{_rel(r)}:{linea}"
        for r in _archivos_deudas()
        for linea, _mod, _nombres, nivel in _imports(r)
        if nivel > 0
    ]
    assert len(_archivos_deudas()) >= 8
    assert hallazgos == []


def test_a2_direccion_unica():
    """A2: services no importa routers ni fastapi; el modelo y los esquemas no suben de capa."""
    prohibidos_servicio = ("app.routers", "fastapi", "starlette")
    hallazgos = []
    for ruta in sorted(PAQUETE.rglob("*.py")):
        for linea, mod, _n, _nivel in _imports(ruta):
            if mod.startswith(prohibidos_servicio):
                hallazgos.append(f"{_rel(ruta)}:{linea} {mod}")
    for linea, mod, _n, _nivel in _imports(MODELO):
        if mod.startswith("app.") and not mod.startswith(("app.core", "app.models")):
            hallazgos.append(f"{_rel(MODELO)}:{linea} {mod}")
    for linea, mod, _n, _nivel in _imports(ESQUEMAS):
        if mod.startswith(("app.services", "app.routers")):
            hallazgos.append(f"{_rel(ESQUEMAS)}:{linea} {mod}")
    assert hallazgos == []


def test_a3_el_resto_de_la_app_usa_solo_la_puerta_publica():
    """A3: fuera del módulo, solo `from app.services.deudas import <público>`."""
    publicos = _publicos()
    assert publicos == {"DeudaResumen", "PagoPendiente", "ResumenDeudas", "resumen_deudas"}
    hallazgos = []
    for ruta in sorted(APP.rglob("*.py")):
        rel = _rel(ruta)
        if rel.startswith("app/services/deudas/") or rel in ROUTERS_PROPIOS:
            continue
        es_anotar_division = rel.startswith("app/services/division/anotar_") and rel.endswith(".py")
        for linea, mod, nombres, _nivel in _imports(ruta):
            if mod.startswith("app.services.deudas."):
                if es_anotar_division and mod == "app.services.deudas.deudas_de_grupo":
                    continue
                hallazgos.append(f"{rel}:{linea} {mod}")
            elif mod == "app.services.deudas":
                permitidos = publicos | ({"deudas_de_grupo"} if es_anotar_division else set())
                fuera = [n for n in nombres if n not in permitidos]
                if fuera or not nombres:
                    hallazgos.append(f"{rel}:{linea} {mod} {fuera}")
            elif mod == "app.services" and "deudas" in nombres:
                hallazgos.append(f"{rel}:{linea} from app.services import deudas")
    assert hallazgos == []


def test_a4_modulos_chicos():
    """A4: ningún módulo del paquete de deudas pasa de 400 líneas."""
    largos = {
        _rel(r): n
        for r in sorted(PAQUETE.rglob("*.py"))
        if (n := len(r.read_text(encoding="utf-8").splitlines())) > TOPE_LINEAS_MODULO
    }
    assert largos == {}
