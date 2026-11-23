# -*- coding: utf-8 -*-
"""tests/test_v1_frases_bot.py — Validación del archivo scripts/evaluacion/frases_bot.json."""
from __future__ import annotations

import json
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
FRASES_BOT_PATH = BACKEND_ROOT / "scripts" / "evaluacion" / "frases_bot.json"
CLAUDE_AGREGAR_PATH = Path(r"D:\Argentum\claude_tmp\v1\frases_bot_v1_agregar.json")


def test_frases_bot_525_y_b385_a_b525_iguales():
    data = json.loads(FRASES_BOT_PATH.read_text(encoding="utf-8"))
    frases = data["frases"]
    assert len(frases) == 525

    ids = [f["id"] for f in frases]
    assert len(set(ids)) == 525
    esperados = [f"B{i:03d}" for i in range(1, 526)]
    assert ids == esperados

    if CLAUDE_AGREGAR_PATH.exists():
        agregar = json.loads(CLAUDE_AGREGAR_PATH.read_text(encoding="utf-8"))["agregar"]
        sin_origen = [{k: v for k, v in item.items() if k != "origen"} for item in agregar]
        assert frases[384:] == sin_origen
    else:
        for item in frases[384:]:
            assert "origen" not in item
            assert list(item.keys()) == [
                "id",
                "funcion",
                "mensajes",
                "confirmar",
                "esperado",
            ]
