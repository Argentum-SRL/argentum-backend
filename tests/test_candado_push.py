# -*- coding: utf-8 -*-
"""Tests del candado antes de subir (scripts/ci/candado_push.py, 16/12/2026). No usan git."""
from __future__ import annotations

from scripts.ci.candado_push import TOPE_LINEAS, es_archivo_de_claves, excedidos, migraciones


def test_tope_frena_solo_lo_que_pasa_las_1300_lineas(tmp_path):
    (tmp_path / "justo.py").write_text("x = 1\n" * TOPE_LINEAS, encoding="utf-8")
    (tmp_path / "pasado.py").write_text("x = 1\n" * (TOPE_LINEAS + 1), encoding="utf-8")
    (tmp_path / "largo.md").write_text("linea\n" * 5000, encoding="utf-8")
    rutas = ["justo.py", "pasado.py", "largo.md", "borrado.py"]
    assert excedidos(tmp_path, rutas) == [("pasado.py", 1301)]


def test_tope_cuenta_igual_con_finales_crlf(tmp_path):
    (tmp_path / "crlf.py").write_bytes(b"x = 1\r\n" * (TOPE_LINEAS + 1))
    assert excedidos(tmp_path, ["crlf.py"]) == [("crlf.py", 1301)]


def test_archivos_de_claves():
    for rel in (".env", "app/.env", ".env.produccion", "railway.env", "certs/clave.pem",
                "x.KEY", "firma.p12", "firma.pfx"):
        assert es_archivo_de_claves(rel), rel
    for rel in ("app/core/config.py", "environment.py", "docs/claves.md", "keys.py", "REGLAS.md"):
        assert not es_archivo_de_claves(rel), rel


def test_migraciones_solo_de_alembic_versions():
    rutas = ["alembic/versions/a1_nueva.py", "alembic/env.py", "app/models/x.py",
             "alembic/versions/notas.md", "alembic\\versions\\b2_otra.py"]
    assert migraciones(rutas) == ["alembic/versions/a1_nueva.py", "alembic\\versions\\b2_otra.py"]
