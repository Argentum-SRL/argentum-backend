# -*- coding: utf-8 -*-
"""
scripts/ci/candado_push.py — Candado del backend antes de cada push y en la CI (16/12/2026).

Se corre desde la raíz del repo:
  - en la PC, desde el hook .githooks/pre-push (se activa una vez por PC con
    git config core.hooksPath .githooks);
  - en GitHub Actions, con --ci.
Controles que frenan (devuelve 1):
  1. pyflakes de app/ en 0 mensajes.
  2. Ningún archivo .py versionado de más de 1.300 líneas.
  3. Ningún archivo de claves versionado (.env, .pem, .key, .p12, .pfx).
Aviso que no frena (solo en la PC): si lo que se sube trae migraciones nuevas, recuerda
que se aplican a producción antes del push y que hay que avisarle a Sebastián.
"""
from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

# Tope de líneas por archivo (regla de CLAUDE.md).
TOPE_LINEAS = 1300
# Extensiones de archivos de claves que nunca se versionan.
EXTENSIONES_CLAVE = (".pem", ".key", ".p12", ".pfx")
# Carpeta de las migraciones de Alembic.
CARPETA_MIGRACIONES = "alembic/versions/"
# SHA vacío que manda git cuando la rama remota no existe todavía.
SHA_VACIO = "0" * 40


def excedidos(raiz: Path, rutas: list[str], tope: int = TOPE_LINEAS) -> list[tuple[str, int]]:
    """Devuelve los .py de la lista que tienen más líneas que el tope, con su cantidad."""
    salida: list[tuple[str, int]] = []
    for rel in rutas:
        if not rel.endswith(".py"):
            continue
        archivo = raiz / rel
        if not archivo.is_file():
            continue
        cantidad = len(archivo.read_bytes().splitlines())
        if cantidad > tope:
            salida.append((rel, cantidad))
    return salida


def es_archivo_de_claves(rel: str) -> bool:
    """True si el nombre del archivo es de los que guardan claves (.env y certificados)."""
    nombre = rel.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if nombre == ".env" or nombre.startswith(".env.") or nombre.endswith(".env"):
        return True
    return nombre.endswith(EXTENSIONES_CLAVE)


def migraciones(rutas: list[str]) -> list[str]:
    """Filtra de la lista los archivos .py de migraciones de Alembic."""
    return sorted({r for r in rutas if r.replace("\\", "/").startswith(CARPETA_MIGRACIONES) and r.endswith(".py")})


def _git(raiz: Path, *args: str) -> list[str]:
    """Corre un git de solo lectura y devuelve sus líneas no vacías."""
    r = subprocess.run(["git", *args], cwd=raiz, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", check=True)
    return [linea for linea in r.stdout.splitlines() if linea.strip()]


def _mensajes_pyflakes(raiz: Path) -> list[str] | None:
    """Mensajes de pyflakes sobre app/; None si pyflakes no está instalado."""
    try:
        from pyflakes import api
        from pyflakes.reporter import Reporter
    except ImportError:
        return None
    salida, errores = io.StringIO(), io.StringIO()
    api.checkRecursive([str(raiz / "app")], Reporter(salida, errores))
    return [m for m in (salida.getvalue() + errores.getvalue()).splitlines() if m.strip()]


def _agregados_en_el_push(raiz: Path, lineas_stdin: list[str]) -> list[str]:
    """Archivos que agregan los commits que se están subiendo (datos que git pasa al hook)."""
    agregados: list[str] = []
    for linea in lineas_stdin:
        partes = linea.split()
        if len(partes) != 4 or partes[1] == SHA_VACIO:
            continue
        local, remoto = partes[1], partes[3]
        if remoto == SHA_VACIO:
            agregados += _git(raiz, "log", "--name-only", "--diff-filter=A", "--format=", local, "--not", "--remotes")
        else:
            agregados += _git(raiz, "diff", "--name-only", "--diff-filter=A", remoto, local)
    return agregados


def main(argv: list[str]) -> int:
    raiz = Path.cwd()
    en_ci = "--ci" in argv
    problemas = 0
    print("Argentum: candado del backend antes de subir...")

    mensajes = _mensajes_pyflakes(raiz)
    if mensajes is None:
        print("FALLA: falta pyflakes. Instalalo con: pip install -r requirements-dev.txt")
        problemas += 1
    elif mensajes:
        print(f"FALLA: pyflakes encontró {len(mensajes)} problema(s) en app/:")
        for m in mensajes:
            print(f"  {m}")
        problemas += 1

    versionados = _git(raiz, "ls-files")
    for rel, cantidad in excedidos(raiz, versionados):
        print(f"FALLA: {rel} tiene {cantidad} líneas (tope {TOPE_LINEAS}). Partilo en archivos.")
        problemas += 1
    for rel in versionados:
        if es_archivo_de_claves(rel):
            print(f"FALLA: {rel} es un archivo de claves y no se sube nunca. Sacalo con: git rm --cached {rel}")
            problemas += 1

    if not en_ci:
        lineas = [] if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read().splitlines()
        nuevas = migraciones(_agregados_en_el_push(raiz, lineas))
        if nuevas:
            print("AVISO: este push trae migraciones nuevas. Railway las aplica solas a producción al deployar:")
            for m in nuevas:
                print(f"  {m}")
            print("Avisale a Sebastián antes de subirlas.")

    print("Candado: OK" if problemas == 0 else f"Candado: {problemas} problema(s)")
    return 1 if problemas else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
