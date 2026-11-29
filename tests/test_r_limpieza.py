# -*- coding: utf-8 -*-
"""
tests/test_r_limpieza.py — Controles estáticos y de rutas del Bloque R.
"""
from __future__ import annotations

import ast
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient

from app.core.auth import crear_access_token
from app.main import app

BACKEND_DIR = Path(__file__).resolve().parents[1]

SIMBOLOS_VIEJOS = (
    "PerfilFinanciero",
    "HistorialPerfilFinanciero",
    "recalcular_perfil_tras_confirmacion",
    "guardar_snapshot_historial",
    "calcular_perfil_nuevo",
    "generar_texto_contexto_ia",
    "_job_actualizar_perfiles",
    "actualizar_perfiles_financieros",
)


def test_r_limpieza_sin_simbolos_viejos_en_app_y_scripts():
    hallados: list[str] = []
    for carpeta in ("app", "scripts"):
        raiz = BACKEND_DIR / carpeta
        for ruta in sorted(raiz.rglob("*.py")):
            if "backups" in ruta.parts or "__pycache__" in ruta.parts:
                continue
            texto = ruta.read_text(encoding="utf-8", errors="replace")
            for sim in SIMBOLOS_VIEJOS:
                if sim in texto:
                    hallados.append(f"{ruta.relative_to(BACKEND_DIR)}:{sim}")
    assert hallados == []


def test_r_limpieza_rutas_viejas_eliminadas():
    token = crear_access_token("00000000-0000-0000-0000-000000000001")
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        r_recalc = client.post("/api/v1/perfil-financiero/recalcular", headers=headers)
        r_hist = client.get("/api/v1/perfil-financiero/historial", headers=headers)
    assert r_recalc.status_code in (404, 405)
    assert r_hist.status_code in (404, 405)


def test_r_limpieza_textos_no_importa_oraculo():
    ruta = BACKEND_DIR / "app" / "services" / "perfil_financiero_textos.py"
    src = ruta.read_text(encoding="utf-8")
    assert "oraculo_perfil" not in src
    tree = ast.parse(src, filename=str(ruta))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "oraculo" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            assert "oraculo" not in (node.module or "")


def test_r_limpieza_alembic_head_unico():
    # Decisión D-J4H: verifica un único head y que b7c8d9e0f1a2 siga en su cadena.
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    ancestros = {
        rev.revision for rev in script.walk_revisions(head=heads[0], base="base")
    }
    assert "b7c8d9e0f1a2" in ancestros
