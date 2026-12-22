"""
7.1 T3 — API del descubierto: las billeteras en negativo, la respuesta Sí / No / No sé, el
descubierto en el resumen con su costo estimado, los errores con su texto y que los textos nuevos
cumplen REGLAS_TEXTOS_WEB.md.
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
from app.models.usuario import Moneda
from app.services.deudas import errores
from app.services.deudas.descubierto import TEXTO_PREGUNTA, _texto
from tests.deudas.ayuda_debes import cuenta_libre, tasa_bcra
from tests.deudas.ayuda_deudas import crear_usuario
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"ds{uuid4().hex[:6]}@argentum.com")
    banco = cuenta_libre(sdb, usuario, "Galicia", saldo="-100000")
    efectivo = cuenta_libre(sdb, usuario, "Efectivo", saldo="-500", es_efectivo=True)
    tasa_bcra(sdb, "60", HOY)
    sdb.commit()
    fijar_hoy(monkeypatch, HOY)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    yield TestClient(app), usuario, banco, efectivo


def test_dapi1_pregunta_si_resumen_y_no(api):
    """DAPI1: de punta a punta por la API."""
    cliente, _usuario, banco, efectivo = api
    r = cliente.get("/deudas/saldos-negativos")
    assert r.status_code == 200, r.text
    por_cuenta = {c["billetera_id"]: c for c in r.json()}
    assert por_cuenta[str(banco.id)]["estado"] == "pregunta"
    assert por_cuenta[str(efectivo.id)]["estado"] == "falta_anotar"

    r = cliente.put(f"/deudas/descubierto/{banco.id}", json={"respuesta": "si"})
    assert r.status_code == 200, r.text
    cuenta = r.json()
    assert (cuenta["estado"], cuenta["respuesta"], D(cuenta["usado"])) == (
        "descubierto", "si", D("100000")
    )
    assert (D(cuenta["costo_mensual"]), cuenta["es_estimado"]) == (D("5967.13"), True)

    r = cliente.get(f"/deudas/descubierto/{banco.id}")
    assert r.status_code == 200 and r.json()["deuda_id"] == cuenta["deuda_id"]

    r = cliente.get("/deudas/resumen")
    [item] = r.json()["debes"]
    assert (item["tipo"], D(item["saldo"]), D(item["costo_mensual"])) == (
        "descubierto", D("100000"), D("5967.13")
    )

    r = cliente.get(f"/deudas/{cuenta['deuda_id']}")
    assert r.status_code == 200 and r.json()["cuotas"] == []

    r = cliente.put(f"/deudas/descubierto/{banco.id}", json={"respuesta": "no"})
    assert r.status_code == 200 and r.json()["estado"] == "falta_anotar"
    assert cliente.get("/deudas/resumen").json()["debes"] == []
    assert cliente.get(f"/deudas/{cuenta['deuda_id']}").status_code == 404


def test_dapi2_errores_con_su_texto(api):
    """DAPI2: respuesta rara, billetera que no puede tener descubierto o que no existe."""
    cliente, _usuario, banco, efectivo = api
    casos = [
        (banco.id, "quizas", 400, errores.FALTA_RESPUESTA),
        (efectivo.id, "si", 400, errores.SOLO_BANCO_DESCUBIERTO),
        (uuid4(), "si", 404, errores.NO_EXISTE_CUENTA),
    ]
    for billetera_id, respuesta, codigo, texto in casos:
        r = cliente.put(f"/deudas/descubierto/{billetera_id}", json={"respuesta": respuesta})
        assert (r.status_code, r.json()["error"]["message"]) == (codigo, texto)
    r = cliente.get(f"/deudas/descubierto/{uuid4()}")
    assert (r.status_code, r.json()["error"]["message"]) == (404, errores.NO_EXISTE_CUENTA)


def test_dapi3_el_descubierto_se_cambia_desde_la_billetera(api):
    """DAPI3: pagar, cancelar, cambiar la cuenta o eliminar un descubierto vuelve con su texto."""
    cliente, _usuario, banco, _efectivo = api
    deuda_id = cliente.put(
        f"/deudas/descubierto/{banco.id}", json={"respuesta": "si"}
    ).json()["deuda_id"]
    pedidos = [
        cliente.post(f"/deudas/{deuda_id}/pagos", json={"monto": "1000"}),
        cliente.post(f"/deudas/{deuda_id}/cancelar", json={}),
        cliente.patch(f"/deudas/{deuda_id}", json={"billetera_id": None}),
        cliente.delete(f"/deudas/{deuda_id}"),
    ]
    for r in pedidos:
        assert (r.status_code, r.json()["error"]["message"]) == (400, errores.DESCUBIERTO_SOLO_CUENTA)
    r = cliente.patch(f"/deudas/{deuda_id}", json={"nombre": "Galicia cuenta corriente"})
    assert r.status_code == 200 and r.json()["resumen"]["nombre"] == "Galicia cuenta corriente"
    assert D(cliente.get("/deudas/resumen").json()["total_debes"]["ARS"]) == D("100000")


def test_dapi4_textos_nuevos_cumplen_las_reglas_de_la_web():
    """DAPI4: los textos de error y los avisos de cada estado pasan problemas_texto_web."""
    textos = [
        errores.FALTA_RESPUESTA,
        errores.SOLO_BANCO_DESCUBIERTO,
        errores.DESCUBIERTO_SOLO_CUENTA,
        TEXTO_PREGUNTA,
    ]
    for estado in ("pregunta", "falta_anotar", "descubierto", "al_dia"):
        for usado, costo in ((D("0"), D("0")), (D("100000"), D("5967.13")), (D("1000"), None)):
            textos.append(_texto(estado, "Galicia", D("-100000"), Moneda.ARS, usado, costo))
    problemas = {t: problemas_texto_web(t) for t in textos if problemas_texto_web(t)}
    assert problemas == {}
