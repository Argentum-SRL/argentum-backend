"""
7.1 T7b — Lo que la web necesita del servidor para repartir y para abrir una deuda desde
Transacciones: la vista previa del reparto usa los mismos controles que guardar y no escribe
nada; una transacción de una deuda dice qué parte es y con qué movimiento va; por el movimiento
se llega a su deuda (y nunca a la de otra persona).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.deuda import Deuda
from app.services.deudas import errores
from tests.deudas.ayuda_debes import cuenta_libre
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias, gasto, ingreso
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 22)
D = Decimal
VISTA = "/deudas/gastos-compartidos/vista-previa"


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"tw{uuid4().hex[:6]}@argentum.com")
    cuenta = cuenta_libre(sdb, usuario, saldo="100000")
    cats = categorias(sdb)
    sdb.commit()
    fijar_hoy(monkeypatch, HOY)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    yield TestClient(app), usuario, cuenta, cats


def test_tweb1_vista_previa_igual_que_guardar(api, sdb):
    """TWEB1: la vista previa da lo mismo que guardar y no anota nada."""
    cliente, usuario, cuenta, cats = api
    personas = [{"nombre": "Juan"}, {"nombre": "Ana"}]
    r = cliente.post(VISTA, json={"monto": "100", "personas": personas})
    assert r.status_code == 200, r.text
    assert (D(r.json()["mi_parte"]), [D(p) for p in r.json()["partes"]]) == (
        D("33.34"), [D("33.33"), D("33.33")]
    )
    a_mano = [{"nombre": "Juan", "monto": "70"}, {"nombre": "Ana", "monto": "10.5"}]
    r = cliente.post(VISTA, json={"monto": "100", "personas": a_mano})
    assert (D(r.json()["mi_parte"]), [D(p) for p in r.json()["partes"]]) == (
        D("19.50"), [D("70.00"), D("10.50")]
    )
    assert sdb.execute(select(func.count(Deuda.id))).scalar_one() == 0

    cena = gasto(sdb, usuario, cuenta, cats, "100", HOY)
    sdb.commit()
    r = cliente.post(
        "/deudas/gastos-compartidos", json={"transaccion_id": str(cena.id), "personas": personas}
    )
    assert r.status_code == 201 and D(r.json()["mi_parte"]) == D("33.34")


def test_tweb2_vista_previa_frena_igual_que_guardar(api):
    """TWEB2: sin personas, repetidas, montos a medias o sin parte propia: el mismo texto."""
    cliente, *_ = api
    casos = [
        ([], errores.FALTAN_PERSONAS),
        ([{"nombre": "Ana"}, {"nombre": " ana "}], errores.PERSONA_REPETIDA),
        ([{"nombre": "Ana"}, {"nombre": " "}], errores.FALTA_NOMBRE),
        ([{"nombre": "Ana", "monto": "10"}, {"nombre": "Leo"}], errores.MONTOS_INCOMPLETOS),
        ([{"nombre": "Ana", "monto": "100"}], errores.PARTE_PROPIA),
    ]
    for personas, texto in casos:
        r = cliente.post(VISTA, json={"monto": "100", "personas": personas})
        assert (r.status_code, r.json()["error"]["message"]) == (400, texto)


def test_tweb3_la_transaccion_lleva_a_su_deuda(api, sdb):
    """TWEB3: rol y movimiento en la transacción; por el movimiento se abre la deuda."""
    cliente, usuario, cuenta, cats = api
    plata = ingreso(sdb, usuario, cuenta, cats, "5000", HOY)
    sdb.commit()
    antes = cliente.get(f"/transacciones/{plata.id}").json()
    assert (antes["rol_deuda"], antes["movimiento_deuda_id"]) == (None, None)

    r = cliente.post("/deudas/cobros", json={"transaccion_id": str(plata.id), "nombre": "Juan"})
    assert r.status_code == 201, r.text
    deuda_id = r.json()["resumen"]["id"]
    tx = cliente.get(f"/transacciones/{plata.id}").json()
    assert tx["rol_deuda"] == "cobrado"
    r = cliente.get(f"/deudas/por-movimiento/{tx['movimiento_deuda_id']}")
    assert (r.status_code, r.json()["resumen"]["id"]) == (200, deuda_id)

    r = cliente.get(f"/deudas/por-movimiento/{uuid4()}")
    assert (r.status_code, r.json()["error"]["message"]) == (404, errores.NO_EXISTE_MOVIMIENTO)


def test_tweb4_la_deuda_de_otra_persona_no_se_abre(api, sdb, monkeypatch):
    """TWEB4: con el movimiento de otra persona, 404."""
    cliente, usuario, cuenta, cats = api
    plata = ingreso(sdb, usuario, cuenta, cats, "5000", HOY)
    sdb.commit()
    cliente.post("/deudas/cobros", json={"transaccion_id": str(plata.id), "nombre": "Juan"})
    mov = cliente.get(f"/transacciones/{plata.id}").json()["movimiento_deuda_id"]
    otra = crear_usuario(sdb, f"to{uuid4().hex[:6]}@argentum.com")
    sdb.commit()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: otra)
    r = cliente.get(f"/deudas/por-movimiento/{mov}")
    assert (r.status_code, r.json()["error"]["message"]) == (404, errores.NO_EXISTE_MOVIMIENTO)
