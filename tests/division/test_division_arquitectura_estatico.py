"""
7.14 D0 — Reglas de carpetas e imports de la división de gastos (control estático con AST),
iguales a las de deudas (tests/deudas/test_deudas_arquitectura_estatico.py).

- DV1: imports absolutos desde app.
- DV2: dirección única routers → services → models: app/services/division no importa routers,
  fastapi ni starlette; el modelo solo importa de app.core y app.models; los esquemas no
  importan services ni routers.
- DV3: el resto de la app usa solo la puerta pública (__all__ de app.services.division).
- DV4: cada módulo del paquete tiene como mucho 400 líneas.
- DV5: el motor (calculo.py y pases.py) es puro: sin base, sin modelos, sin fecha de hoy, sin IA
  y sin float ni round, que pierden centavos.
"""
from __future__ import annotations

import ast
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
APP = RAIZ / "app"
PAQUETE = APP / "services" / "division"
MODELO = APP / "models" / "division.py"
ESQUEMAS = (
    APP / "schemas" / "division.py",
    APP / "schemas" / "division_grupos.py",
    APP / "schemas" / "division_compartir.py",
    APP / "schemas" / "division_invitado.py",
    APP / "schemas" / "division_ticket.py",
)
VALORES = APP / "core" / "division.py"
ROUTERS_PROPIOS = {
    "app/routers/division.py",
    "app/routers/division_invitado.py",
    "app/routers/division_ticket.py",
}
MOTOR = (PAQUETE / "calculo.py", PAQUETE / "pases.py")
PERMITIDO_EN_EL_MOTOR = (
    "__future__", "collections", "dataclasses", "decimal", "fractions", "typing",
    "app.core.division", "app.services.division",
)
TOPE_LINEAS_MODULO = 400


def _rel(ruta: Path) -> str:
    return ruta.relative_to(RAIZ).as_posix()


def _imports(ruta: Path) -> list[tuple[int, str, list[str], int]]:
    """(línea, módulo, nombres, nivel) de cada import del archivo."""
    arbol = ast.parse(ruta.read_text(encoding="utf-8"), filename=str(ruta))
    salida = []
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.ImportFrom):
            nombres = [a.name for a in nodo.names]
            salida.append((nodo.lineno, nodo.module or "", nombres, nodo.level))
        elif isinstance(nodo, ast.Import):
            salida.extend((nodo.lineno, alias.name, [], 0) for alias in nodo.names)
    return salida


def _de(modulo: str, raices: tuple[str, ...]) -> bool:
    return any(modulo == r or modulo.startswith(r + ".") for r in raices)


def test_dv1_imports_absolutos():
    """DV1: ningún import relativo en el código de la división."""
    propios = [RAIZ / r for r in ROUTERS_PROPIOS]
    archivos = [*PAQUETE.rglob("*.py"), MODELO, *ESQUEMAS, VALORES, *propios]
    assert len(archivos) == 67
    assert [f"{_rel(r)}:{ln}" for r in archivos for ln, _m, _n, nivel in _imports(r) if nivel] == []


def test_dv2_direccion_unica():
    """DV2: nadie importa hacia arriba."""
    hallazgos = [
        f"{_rel(r)}:{ln} {mod}"
        for r in sorted(PAQUETE.rglob("*.py"))
        for ln, mod, _n, _nivel in _imports(r)
        if _de(mod, ("app.routers", "fastapi", "starlette"))
    ]
    hallazgos += [
        f"{_rel(MODELO)}:{ln} {mod}" for ln, mod, _n, _nivel in _imports(MODELO)
        if _de(mod, ("app",)) and not _de(mod, ("app.core", "app.models"))
    ]
    hallazgos += [
        f"{_rel(esq)}:{ln} {mod}"
        for esq in ESQUEMAS
        for ln, mod, _n, _nivel in _imports(esq)
        if _de(mod, ("app.services", "app.routers"))
    ]
    hallazgos += [
        f"{_rel(VALORES)}:{ln} {mod}" for ln, mod, _n, _nivel in _imports(VALORES)
        if _de(mod, ("app",))
    ]
    assert hallazgos == []


def test_dv3_el_resto_de_la_app_usa_solo_la_puerta_publica():
    """DV3: fuera del módulo, solo `from app.services.division import <público>`."""
    from app.services import division

    assert division.__all__ == ["desvincular_usuario"]
    hallazgos = []
    for ruta in sorted(APP.rglob("*.py")):
        rel = _rel(ruta)
        if rel.startswith("app/services/division/") or rel in ROUTERS_PROPIOS:
            continue
        for ln, mod, nombres, _nivel in _imports(ruta):
            if mod.startswith("app.services.division."):
                hallazgos.append(f"{rel}:{ln} {mod}")
            elif mod == "app.services.division" and not set(nombres) <= set(division.__all__):
                hallazgos.append(f"{rel}:{ln} {mod} {nombres}")
            elif mod == "app.services" and "division" in nombres:
                hallazgos.append(f"{rel}:{ln} from app.services import division")
    assert hallazgos == []


def test_dv4_modulos_chicos():
    """DV4: ningún módulo del paquete pasa de 400 líneas."""
    lineas = {
        _rel(r): len(r.read_text(encoding="utf-8").splitlines()) for r in PAQUETE.rglob("*.py")
    }
    assert {r: n for r, n in lineas.items() if n > TOPE_LINEAS_MODULO} == {}


def test_dv5_el_motor_es_puro_y_sin_float():
    """DV5: el motor solo usa Decimal, Fraction y enteros."""
    hallazgos = []
    for ruta in MOTOR:
        for ln, mod, _n, _nivel in _imports(ruta):
            if not _de(mod, PERMITIDO_EN_EL_MOTOR):
                hallazgos.append(f"{_rel(ruta)}:{ln} {mod}")
        for nodo in ast.walk(ast.parse(ruta.read_text(encoding="utf-8"))):
            if isinstance(nodo, ast.Constant) and isinstance(nodo.value, float):
                hallazgos.append(f"{_rel(ruta)}:{nodo.lineno} {nodo.value}")
            if isinstance(nodo, ast.Name) and nodo.id in ("float", "round"):
                hallazgos.append(f"{_rel(ruta)}:{nodo.lineno} {nodo.id}")
    assert hallazgos == []
