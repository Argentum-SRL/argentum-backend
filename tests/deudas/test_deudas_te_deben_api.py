"""
7.1 T2 — API de Te deben: prestar, repartir un gasto ya anotado o uno nuevo, cobrar desde
"¿Qué es esta plata?" y deshacerlo, perdonar; los errores llegan con su texto; la misma
Idempotency-Key no anota dos veces; los textos nuevos cumplen REGLAS_TEXTOS_WEB.md.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.reglas_texto_web import problemas_texto_web
from app.main import app
from app.services import que_es_plata_service
from app.services.deudas import errores
from tests.deudas.ayuda_debes import cuenta_libre, txs_de_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias, gasto, ingreso
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"tb{uuid4().hex[:6]}@argentum.com")
    cuenta = cuenta_libre(sdb, usuario, saldo="100000")
    cats = categorias(sdb)
    sdb.commit()
    fijar_hoy(monkeypatch, HOY)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    yield TestClient(app), usuario, cuenta, cats


def test_tapi1_prestar_repartir_cobrar_y_perdonar(api, sdb):
    """TAPI1: de punta a punta por la API."""
    cliente, usuario, cuenta, cats = api
    r = cliente.post("/deudas/te-deben", json={
        "nombre": "Juan", "monto": "20000", "billetera_id": str(cuenta.id),
        "fecha_acordada": "2026-12-30",
    })
    assert r.status_code == 201, r.text
    juan_id = r.json()["resumen"]["id"]
    assert (r.json()["resumen"]["sentido"], r.json()["resumen"]["proximo"]["fecha"]) == (
        "te_deben", "2026-12-30"
    )

    cena = gasto(sdb, usuario, cuenta, cats, "30000", HOY)
    sdb.commit()
    r = cliente.post("/deudas/gastos-compartidos", json={
        "transaccion_id": str(cena.id), "personas": [{"nombre": "Juan"}, {"nombre": "Ana"}],
    })
    assert r.status_code == 201, r.text
    assert (D(r.json()["mi_parte"]), [(d["nombre"], D(d["saldo"])) for d in r.json()["deudas"]]) == (
        D("10000"), [("Juan", D("30000")), ("Ana", D("10000"))]
    )

    r = cliente.post("/deudas/gastos-compartidos", json={
        "gasto": {
            "tipo": "egreso", "monto": "9000", "moneda": "ARS", "fecha": "2026-12-17",
            "descripcion": "Pizza", "categoria_id": str(cats["comida"]["categoria"].id),
            "metodo_pago": "debito", "billetera_id": str(cuenta.id),
        },
        "personas": [{"nombre": "Leo", "monto": "6000"}],
    })
    assert r.status_code == 201, r.text
    assert D(r.json()["mi_parte"]) == D("3000")
    sdb.refresh(cuenta)
    assert cuenta.saldo_actual == D("41000")

    plata = ingreso(sdb, usuario, cuenta, cats, "5000", HOY)
    sdb.commit()
    r = cliente.post("/deudas/cobros", json={"transaccion_id": str(plata.id), "deuda_id": juan_id})
    assert r.status_code == 201 and D(r.json()["resumen"]["saldo"]) == D("25000")
    r = cliente.post(f"/deudas/cobros/{plata.id}/deshacer")
    assert r.status_code == 200
    assert {d["nombre"]: D(d["saldo"]) for d in r.json()["te_deben"]}["Juan"] == D("30000")
    r = cliente.post("/transacciones/" + str(plata.id) + "/que-es-esta-plata", json={"opcion": "me_pagaron"})
    assert r.status_code == 200, r.text

    r = cliente.post(f"/deudas/{juan_id}/perdonar", json={"familiar": True})
    assert r.status_code == 200 and r.json()["estado"] == "perdonada"
    perdon = next(t for t in txs_de_usuario(sdb, usuario) if t.rol_deuda == "perdon")
    assert perdon.subcategoria_id == cats["otros_gasto"]["Ayuda familiar"].id
    sdb.refresh(cuenta)
    assert cuenta.saldo_actual == D("46000")
    assert {d["nombre"] for d in cliente.get("/deudas/resumen").json()["te_deben"]} == {"Ana", "Leo"}


def test_tapi2_errores_e_idempotencia(api, sdb):
    """TAPI2: errores con su texto y código; la misma clave no anota dos veces."""
    cliente, usuario, cuenta, cats = api
    cena = gasto(sdb, usuario, cuenta, cats, "1000", HOY)
    sdb.commit()
    malos = [
        ("/deudas/te-deben", {"nombre": "x", "monto": "0"}, 400, errores.MONTO_CERO),
        ("/deudas/gastos-compartidos", {"personas": [{"nombre": "A"}]}, 400, errores.FALTA_GASTO),
        ("/deudas/gastos-compartidos", {"transaccion_id": str(uuid4()), "personas": [{"nombre": "A"}]}, 404, errores.NO_EXISTE_MOVIMIENTO_CUENTA),
        ("/deudas/gastos-compartidos", {"transaccion_id": str(cena.id), "personas": []}, 400, errores.FALTAN_PERSONAS),
        ("/deudas/cobros", {"transaccion_id": str(cena.id), "nombre": "Ana"}, 400, errores.SOLO_INGRESO),
        (f"/deudas/cobros/{cena.id}/deshacer", None, 400, errores.NO_ES_COBRO),
        (f"/deudas/{uuid4()}/perdonar", {}, 404, errores.NO_EXISTE_DEUDA),
    ]
    for ruta, cuerpo, codigo, texto in malos:
        kwargs = {"json": cuerpo} if cuerpo is not None else {}
        r = cliente.post(ruta, **kwargs)
        assert (r.status_code, r.json()["error"]["message"]) == (codigo, texto), ruta
    sdb.refresh(cena)
    assert D(str(cena.monto)) == D("1000")

    cuerpo = {"nombre": "Ana", "monto": "700", "billetera_id": str(cuenta.id)}
    clave = {"Idempotency-Key": f"tb-{uuid4().hex}"}
    primera = cliente.post("/deudas/te-deben", json=cuerpo, headers=clave)
    segunda = cliente.post("/deudas/te-deben", json=cuerpo, headers=clave)
    assert primera.status_code == segunda.status_code == 201
    assert primera.json() == segunda.json() and D(primera.json()["resumen"]["saldo"]) == D("700")
    sdb.refresh(cuenta)
    assert cuenta.saldo_actual == D("98300")


def test_tapi3_textos_cumplen_las_reglas_de_la_web():
    """TAPI3: los textos de T2 y el de "¿Qué es esta plata?" pasan problemas_texto_web."""
    textos = list(errores.TODOS) + [que_es_plata_service.TEXTO_PLATA_DE_DEUDA]
    assert {t: problemas_texto_web(t) for t in textos if problemas_texto_web(t)} == {}
