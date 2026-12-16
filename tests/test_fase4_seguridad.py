"""
tests/test_fase4_seguridad.py — fase_4_seguridad (16/12/2026).
S1-S2: versiones mínimas de las dependencias con fallas conocidas (pip-audit) y sin python-jose.
S3: sin la transición de claves de fase_j2_auth, lo guardado con SECRET_KEY ya no vale.
S4-S5: el canario de paso.py es la misma lista que el de seguridad.py y el mensaje la cuenta.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path

from app.core.config import settings

RAIZ = Path(__file__).resolve().parents[1]

# Versión mínima sin fallas conocidas (pip-audit, 16/12/2026).
MINIMOS = {
    "pyjwt": (2, 15, 1),
    "pypdf": (6, 21, 4),
    "pillow": (13, 0, 0),
    "cryptography": (50, 0, 0),
    "certifi": (2026, 10, 18),
    "urllib3": (2, 8, 0),
    "dnspython": (2, 9, 2),
}


def _requisitos() -> dict[str, tuple[str, tuple[int, ...]]]:
    """nombre en minúscula (sin extras) -> (operador, versión) de requirements.txt."""
    salida: dict[str, tuple[str, tuple[int, ...]]] = {}
    for linea in (RAIZ / "requirements.txt").read_text(encoding="utf-8").splitlines():
        linea = linea.split("#", 1)[0].strip()
        m = re.match(r"^([A-Za-z0-9_.\-]+)(\[[^\]]*\])?\s*(==|>=)\s*([0-9][0-9.]*)$", linea)
        if m:
            version = tuple(int(p) for p in m.group(4).split("."))
            salida[m.group(1).lower()] = (m.group(3), version)
    return salida


def test_s1_dependencias_con_version_minima_segura():
    req = _requisitos()
    for nombre, minimo in MINIMOS.items():
        assert nombre in req, f"{nombre} no está en requirements.txt"
        _op, version = req[nombre]
        assert version >= minimo, f"{nombre} {version} < {minimo}"
    assert req["pyjwt"][0] == "==" and req["pypdf"][0] == "=="


def test_s2_sin_python_jose():
    texto = (RAIZ / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "python-jose" not in texto and "python_jose" not in texto


def test_s3_lo_guardado_con_secret_key_ya_no_vale(monkeypatch):
    from app.core.auth import _refresh_token_matches
    from app.core.claves import claves_hmac_verificacion

    monkeypatch.setattr(settings, "HMAC_SECRET_KEY", "clave_hmac_prueba")
    monkeypatch.setattr(settings, "SECRET_KEY", "clave_prueba")
    assert claves_hmac_verificacion() == [b"clave_hmac_prueba"]
    viejo = hmac.new(b"clave_prueba", b"abc", hashlib.sha256).hexdigest()
    nuevo = hmac.new(b"clave_hmac_prueba", b"abc", hashlib.sha256).hexdigest()
    assert _refresh_token_matches("abc", viejo) is False
    assert _refresh_token_matches("abc", nuevo) is True

    # Sin HMAC_SECRET_KEY sigue igual que antes: se usa SECRET_KEY.
    monkeypatch.setattr(settings, "HMAC_SECRET_KEY", "")
    assert claves_hmac_verificacion() == [b"clave_prueba"]
    assert _refresh_token_matches("abc", viejo) is True


def test_s4_canario_es_la_misma_lista_en_los_dos_scripts():
    from scripts.local.paso import REQUIRED_CANARIO_EMAILS
    from scripts.testingadmin.seguridad import CANARIO_MINIMO

    assert REQUIRED_CANARIO_EMAILS == CANARIO_MINIMO
    assert len(set(REQUIRED_CANARIO_EMAILS)) == len(REQUIRED_CANARIO_EMAILS) == 6


def test_s5_mensaje_del_canario_cuenta_los_emails():
    from scripts.local.paso import REQUIRED_CANARIO_EMAILS, verificar_canario_bd

    emails = list(REQUIRED_CANARIO_EMAILS) + ["otra@prueba.com"]
    ok, msg = verificar_canario_bd(emails)
    assert ok is True
    assert msg == "Canario OK: 7 usuarios y todos los 6 emails obligatorios presentes (7 usuarios)."

    ok, msg = verificar_canario_bd(emails[1:])
    assert ok is False
    assert "albanopavia@gmail.com" in msg
