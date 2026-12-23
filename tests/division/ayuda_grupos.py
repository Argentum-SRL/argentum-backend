"""
Ayuda común para los tests de API de grupos, gastos, pases e historial (7.14 D1).

Fija hoy en 2026-12-22, monta el TestClient sobre sdb y arma el grupo base (Ana, Beto, Caro).
"""
from __future__ import annotations

from datetime import date
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from limits.storage import MemoryStorage

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.limiter import limiter
from app.main import app
from app.models.usuario import Usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.reloj import fijar_hoy

HOY_D1 = date(2026, 12, 22)


def crear_cliente(sdb, monkeypatch, nombre: str = "Ana", email: str | None = None) -> tuple[TestClient, Usuario]:
    """Fija hoy en 2026-12-22, crea un usuario y devuelve (TestClient, Usuario)."""
    fijar_hoy(monkeypatch, HOY_D1)
    usuario = crear_usuario(sdb, email or f"div_{uuid4().hex[:6]}@argentum.com")
    usuario.nombre = nombre
    sdb.commit()
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    mem = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", mem)
    monkeypatch.setattr(limiter._limiter, "storage", mem)
    return TestClient(app), usuario


def usar_usuario(monkeypatch, usuario: Usuario) -> None:
    """Cambia el usuario autenticado del TestClient."""
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)


def crear_grupo_base(
    api: TestClient,
    nombre: str = "Viaje",
    moneda: str = "ARS",
    mi_nombre: str = "Ana",
    personas: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Crea el grupo base (Ana, Beto, Caro en pesos) por la API y devuelve el detalle."""
    cuerpo = {
        "nombre": nombre,
        "moneda": moneda,
        "mi_nombre": mi_nombre,
        "personas": (
            personas if personas is not None else [{"nombre": "Beto"}, {"nombre": "Caro"}]
        ),
    }
    r = api.post("/division/grupos", json=cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def ids_personas(grupo_json: dict[str, Any]) -> dict[str, str]:
    """Mapa {nombre: id} de las personas del detalle del grupo."""
    return {p["nombre"]: p["id"] for p in grupo_json["personas"]}


def mensaje_error(respuesta) -> str:
    """Extrae el texto de error de una respuesta HTTP del servidor."""
    cuerpo = respuesta.json()
    if "error" in cuerpo and isinstance(cuerpo["error"], dict):
        return cuerpo["error"]["message"]
    return str(cuerpo.get("detail", cuerpo))
