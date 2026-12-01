# -*- coding: utf-8 -*-
"""
tests/test_k1_textos_api.py — Control de textos del backend sin WhatsApp (fase_k1).
Cubre TA.1 (recorrido AST de detail= y message=) y TA.2 (mensaje de contraseña larga).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.core.security import validar_reglas_password

RAIZ_BACKEND = Path(__file__).resolve().parents[1]

# Palabras y frases prohibidas en respuestas de API y errores visibles (sin mayúsculas).
PROHIBIDOS_API: tuple[str, ...] = (
    "correctamente",
    "exitosamente",
    "con éxito",
    "por favor",
    "error al",
    "no pudimos",
    "inválido",
    "válido",
    "debe ",
    "dashboard",
    "tna",
    "72 bytes",
    "—",
    "–",
)

# Solo se admiten textos marcados "PARA K5" o de app/core/config.py: (archivo, texto, motivo).
EXCEPCIONES: list[tuple[str, str, str]] = []


def _extraer_literales(nodo: ast.AST) -> list[tuple[int, str]]:
    """Extrae todos los literales string y partes fijas de f-strings dentro de un nodo AST."""
    salida: list[tuple[int, str]] = []
    if isinstance(nodo, ast.Constant) and isinstance(nodo.value, str):
        salida.append((nodo.lineno, nodo.value))
    elif isinstance(nodo, ast.JoinedStr):
        partes: list[str] = []
        for valor in nodo.values:
            if isinstance(valor, ast.Constant) and isinstance(valor.value, str):
                partes.append(valor.value)
            else:
                partes.append("{...}")
        salida.append((nodo.lineno, "".join(partes)))
    else:
        for hijo in ast.iter_child_nodes(nodo):
            salida.extend(_extraer_literales(hijo))
    return salida


def _es_archivo_whatsapp(rel_posix: str) -> bool:
    """Excluye el módulo de WhatsApp y mensajes que salen por el bot (van en K5)."""
    if rel_posix.startswith("app/routers/whatsapp/"):
        return True
    if rel_posix in {
        "app/routers/whatsapp_ia.py",
        "app/services/notificacion_whatsapp_service.py",
    }:
        return True
    return False


def test_ta1_sin_prohibidas_en_detail_ni_message():
    """TA.1: ningún detail= de HTTPException ni message= de respuesta tiene términos prohibidos."""
    excepciones_set = {(arch, txt) for arch, txt, _ in EXCEPCIONES}
    infracciones: list[str] = []

    for carpeta in ("app/routers", "app/services"):
        base = RAIZ_BACKEND / carpeta
        for archivo in sorted(base.rglob("*.py")):
            rel = archivo.relative_to(RAIZ_BACKEND).as_posix()
            if _es_archivo_whatsapp(rel):
                continue
            arbol = ast.parse(archivo.read_text(encoding="utf-8"))
            for nodo in ast.walk(arbol):
                candidatos: list[tuple[str, int, str]] = []
                if isinstance(nodo, ast.Call):
                    for kw in nodo.keywords:
                        if kw.arg in ("detail", "message"):
                            for linea, texto in _extraer_literales(kw.value):
                                candidatos.append((kw.arg, linea, texto))
                elif isinstance(nodo, ast.Dict):
                    for clave, valor in zip(nodo.keys, nodo.values):
                        if (
                            isinstance(clave, ast.Constant)
                            and clave.value in ("detail", "message")
                            and valor is not None
                        ):
                            for linea, texto in _extraer_literales(valor):
                                candidatos.append((f'dict["{clave.value}"]', linea, texto))

                for origen, linea, texto in candidatos:
                    if (rel, texto) in excepciones_set:
                        continue
                    texto_min = texto.lower()
                    encontrados = [p for p in PROHIBIDOS_API if p in texto_min]
                    if encontrados:
                        infracciones.append(
                            f"{rel}:{linea} [{origen}] {encontrados} -> {texto!r}"
                        )

    assert infracciones == [], "Textos prohibidos en API:\n" + "\n".join(infracciones)


def test_ta2_mensaje_contrasena_demasiado_larga():
    """TA.2: contraseña de más de 72 bytes devuelve el mensaje exacto sin jerga."""
    clave_larga = "Aa1" + ("x" * 80)
    with pytest.raises(ValueError) as exc_info:
        validar_reglas_password(clave_larga)
    assert str(exc_info.value) == "La contraseña es demasiado larga. Usá una más corta."
