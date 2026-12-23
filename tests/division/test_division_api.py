"""
7.14 D0 — POST /division/calcular: respuesta completa, errores con su texto, topes, solo con
sesión y sin escribir nada; todos los textos cumplen REGLAS_TEXTOS_WEB.md.
"""
from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.reglas_texto_web import problemas_texto_web
from app.main import app
from app.services.division import errores
from tests.deudas.ayuda_deudas import crear_usuario


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"division{uuid4().hex[:6]}@argentum.com")
    sdb.commit()
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    return TestClient(app)


CENA = {
    "personas": [
        {"nombre": "Yo", "puso": "40000"}, {"nombre": "Ángela", "puso": "20000"},
        {"nombre": "Dafne"}, {"nombre": "Natalia"}, {"nombre": "Andrea"},
    ],
    "modo": "items",
    "consumos": [
        {"monto": "38000", "consumen": ["Yo", "Ángela", "Dafne"]},
        {"monto": "18000", "consumen": ["Natalia", "Andrea"]},
    ],
    "extras": [
        {"tipo": "envio", "monto": "2000"},
        {"tipo": "propina", "monto": "2000", "forma": "iguales"},
    ],
}


def test_ap1_la_cena_completa_sin_guardar_nada(api, sdb):
    """AP1: la respuesta entera de la cena de las cinco y ninguna escritura en la base."""
    escrituras: list[str] = []

    def _anotar(_con, _cur, sentencia, *_resto):
        if sentencia.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            escrituras.append(sentencia)

    event.listen(sdb.get_bind(), "before_cursor_execute", _anotar)
    r = api.post("/division/calcular", json=CENA)
    event.remove(sdb.get_bind(), "before_cursor_execute", _anotar)
    assert r.status_code == 200, r.text
    assert escrituras == []

    def _parte(nombre, parte, puso, saldo):
        return {"nombre": nombre, "parte": parte, "puso": puso, "saldo": saldo}

    assert r.json() == {
        "moneda": "ARS", "total": "60000.00", "propina": "0.00", "diferencia": "0.00",
        "partes": [
            _parte("Yo", "13466.67", "40000.00", "26533.33"),
            _parte("Ángela", "13466.67", "20000.00", "6533.33"),
            _parte("Dafne", "13466.66", "0.00", "-13466.66"),
            _parte("Natalia", "9800.00", "0.00", "-9800.00"),
            _parte("Andrea", "9800.00", "0.00", "-9800.00"),
        ],
        "pases": [
            {"de": "Dafne", "a": "Yo", "monto": "13466.66"},
            {"de": "Natalia", "a": "Yo", "monto": "9800.00"},
            {"de": "Andrea", "a": "Ángela", "monto": "6533.33"},
            {"de": "Andrea", "a": "Yo", "monto": "3266.67"},
        ],
    }


def test_ap2_errores_con_su_texto_y_topes(api):
    """AP2: lo que hay que corregir es 400 con su texto; lo que se pasa de tamaño, 422."""
    dos = [{"nombre": "Ana"}, {"nombre": "Beto"}]
    r = api.post("/division/calcular", json={"personas": dos})
    assert r.status_code == 400
    assert errores.FALTA_TOTAL in r.text
    r = api.post("/division/calcular", json={"personas": dos, "total": "100", "moneda": "USD"})
    assert (r.status_code, r.json()["moneda"]) == (200, "USD")
    muchas = [{"nombre": f"P{i}"} for i in range(51)]
    for cuerpo in (
        {"personas": muchas, "total": "100"},
        {"personas": dos, "total": "0"},
        {"personas": dos, "total": "10.005"},
        {"personas": dos, "total": "1000000000000"},
        {"personas": dos, "total": "10", "modo": "a ojo"},
        {"personas": dos, "total": "10", "extras": [{"tipo": "consumo", "monto": "1"}]},
        {"personas": [{"nombre": "Ana", "peso": "0"}, dos[1]], "total": "10"},
        {"personas": dos, "total": "10", "propina_porcentaje": "101"},
    ):
        assert api.post("/division/calcular", json=cuerpo).status_code == 422, cuerpo


def test_ap3_solo_con_sesion(sdb, monkeypatch):
    """AP3: sin sesión no se usa."""
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    assert TestClient(app).post("/division/calcular", json=CENA).status_code == 401


def test_ap4_los_textos_cumplen_las_reglas():
    """AP4: todos los textos de error de la división pasan problemas_texto_web."""
    assert len(set(errores.TODOS)) == len(errores.TODOS) == 68
    propios = {v for k, v in vars(errores).items() if k.isupper() and isinstance(v, str)}
    assert propios == set(errores.TODOS)
    assert {t: problemas_texto_web(t) for t in errores.TODOS if problemas_texto_web(t)} == {}
