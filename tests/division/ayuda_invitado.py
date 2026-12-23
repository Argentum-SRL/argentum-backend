"""
Ayuda común para los tests de invitados sin cuenta en división de gastos (7.14 D3 parte 3).

Expone clientes aislados con su propia jarra de cookies, helpers para crear links y entrar
como invitado, cabeceras Bearer reales (sin override de get_current_user), verificador de
cabeceras HTTP y recorrido recursivo de JSON contra fugas de claves o IDs privados.
"""
from __future__ import annotations

from typing import Any, Iterable
from uuid import UUID

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage

from app.core.auth import crear_access_token
from app.core.limiter import limiter
from app.main import app
from app.models.usuario import Usuario
from app.services.division.invitado_acceso import nombre_cookie_grupo

CLAVES_PROHIBIDAS_SALIDA = frozenset({
    "mi_anotacion",
    "tiene_anotado",
    "mi_anotar",
    "por_decidir",
    "mis_avisos",
    "transaccion_id",
    "cuenta_id",
    "usuario_id",
})

TURNSTILE_OK = "dummy-turnstile-token"


def rutas_invitado() -> list[tuple[str, str]]:
    """Todas las (metodo, path) registradas bajo /division/invitado."""
    salida = []
    for ruta in app.routes:
        if isinstance(ruta, APIRoute) and ruta.path.startswith("/division/invitado"):
            for metodo in sorted(ruta.methods - {"HEAD", "OPTIONS"}):
                salida.append((metodo, ruta.path))
    return sorted(salida)


def reiniciar_limiter(monkeypatch) -> None:
    """Limpia el storage en memoria del rate limiter para tests aislados."""
    mem = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", mem)
    monkeypatch.setattr(limiter._limiter, "storage", mem)


def cliente_invitado() -> TestClient:
    """Cliente independiente con su propia jarra de cookies."""
    return TestClient(app)


def headers_bearer(usuario: Usuario) -> dict[str, str]:
    """Encabezado Authorization real para probar rutas con get_current_user sin override."""
    return {"Authorization": f"Bearer {crear_access_token(usuario.id)}"}


def crear_link(
    api_dueno: TestClient, gid: str, rol: str = "carga", dias: int = 7
) -> tuple[str, str]:
    """Crea un link en el grupo como dueño y devuelve (link_id, token)."""
    r = api_dueno.post(f"/division/grupos/{gid}/links", json={"rol": rol, "dias": dias})
    assert r.status_code == 201, r.text
    datos = r.json()
    return datos["id"], datos["url"].split("/g#", 1)[1]


def entrar_invitado(
    cli: TestClient,
    token: str,
    *,
    participante_id: str | None = None,
    nombre: str | None = None,
    turnstile_token: str = TURNSTILE_OK,
):
    """Llama a POST /division/invitado/entrar con el cliente dado."""
    cuerpo: dict[str, Any] = {"token": token, "turnstile_token": turnstile_token}
    if participante_id is not None:
        cuerpo["participante_id"] = participante_id
    if nombre is not None:
        cuerpo["nombre"] = nombre
    return cli.post("/division/invitado/entrar", json=cuerpo)


def cookie_grupo_de(cli: TestClient, gid: str | UUID) -> str | None:
    """Devuelve el valor de la cookie de sesión de invitado para el grupo, o None."""
    gid_u = gid if isinstance(gid, UUID) else UUID(str(gid))
    return cli.cookies.get(nombre_cookie_grupo(gid_u))


def afirmar_cabeceras_invitado(resp) -> None:
    """Comprueba las tres cabeceras obligatorias en cualquier respuesta de /division/invitado."""
    assert resp.headers.get("x-robots-tag") == "noindex, nofollow", dict(resp.headers)
    assert resp.headers.get("referrer-policy") == "no-referrer", dict(resp.headers)
    assert resp.headers.get("cache-control") == "no-store", dict(resp.headers)


def afirmar_sin_fugas_json(
    payload: Any,
    *,
    emails: Iterable[str] = (),
    ids_prohibidos: Iterable[str | UUID] = (),
    tokens_prohibidos: Iterable[str] = (),
) -> None:
    """Recorre todo el JSON y falla si aparece una clave prohibida, correo, ID privado o token."""
    correos = [e.lower() for e in emails if e]
    prohibidos = [str(x) for x in ids_prohibidos if x]
    tokens = [t for t in tokens_prohibidos if t]

    def _recorrer(obj: Any, ruta: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert k not in CLAVES_PROHIBIDAS_SALIDA, f"Clave prohibida {k!r} en {ruta}"
                _recorrer(v, f"{ruta}.{k}")
        elif isinstance(obj, list):
            for i, el in enumerate(obj):
                _recorrer(el, f"{ruta}[{i}]")
        elif isinstance(obj, str):
            low = obj.lower()
            assert "@" not in obj, f"Posible correo {obj!r} en {ruta}"
            for mail in correos:
                assert mail not in low, f"Correo {mail!r} filtrado en {ruta}"
            for pid in prohibidos:
                assert pid not in obj, f"ID privado {pid!r} filtrado en {ruta}"
            for tok in tokens:
                assert tok not in obj, f"Token filtrado en {ruta}"

    _recorrer(payload, "$")
