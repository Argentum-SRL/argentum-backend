"""
7.1 T1 — API de Debés: altas, detalle, cambios, pagos, cuota no pagada, cancelar y borrar; los
errores llegan con su texto; una transacción de una deuda no se cambia ni se borra desde
Transacciones (sí su descripción); todos los textos nuevos cumplen REGLAS_TEXTOS_WEB.md.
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
from app.services import transaccion_de_grupo, transaccion_service
from app.services.deudas import errores
from tests.deudas.ayuda_debes import banco_intereses, cuenta_libre, tasa_bcra, txs_de_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"api{uuid4().hex[:6]}@argentum.com")
    cuenta = cuenta_libre(sdb, usuario)
    banco_intereses(sdb)
    tasa_bcra(sdb, "66", HOY)
    sdb.commit()
    fijar_hoy(monkeypatch, HOY)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    yield TestClient(app), usuario, cuenta


def test_api1_prestamo_de_punta_a_punta(api, sdb):
    """API1: alta, detalle, cuota real, cuota no pagada, pago, cancelar y borrar."""
    cliente, usuario, cuenta = api
    r = cliente.post("/deudas/prestamos", json={
        "nombre": "Banco Nación", "monto": "1000000", "cuotas": 12,
        "billetera_id": str(cuenta.id), "fecha": "2026-10-10",
    })
    assert r.status_code == 201, r.text
    det = r.json()
    deuda_id = det["resumen"]["id"]
    assert (det["estado"], det["origen_tasa"], len(det["cuotas"]), len(det["movimientos"])) == (
        "activa", "estimada", 12, 13
    )
    assert [c["estado"] for c in det["cuotas"][:3]] == ["paga", "paga", "programada"]
    assert det["resumen"]["es_estimado"] is True
    assert cliente.get(f"/deudas/{deuda_id}").json() == det

    r = cliente.post(f"/deudas/{deuda_id}/cuota-real", json={"cuota": "130000"})
    assert r.status_code == 200 and r.json()["origen_tasa"] == "deducida"
    r = cliente.post(f"/deudas/{deuda_id}/cuotas/2/no-pagada")
    assert r.json()["resumen"]["cuotas_atrasadas"] == 1 and r.json()["cuotas"][1]["dias_atraso"] == 7
    r = cliente.post(f"/deudas/{deuda_id}/pagos", json={})
    assert r.status_code == 201 and r.json()["resumen"]["cuotas_atrasadas"] == 0
    r = cliente.post(f"/deudas/{deuda_id}/cancelar", json={})
    assert r.status_code == 200 and r.json()["estado"] == "saldada"
    assert cliente.get("/deudas/resumen").json()["debes"] == []
    cancelacion = next(m for m in r.json()["movimientos"] if m["nota"] == "Cancelación anticipada")
    r = cliente.delete(f"/deudas/{deuda_id}/movimientos/{cancelacion['id']}")
    assert r.status_code == 200 and r.json()["estado"] == "activa"
    assert cliente.delete(f"/deudas/{deuda_id}").status_code == 204
    assert cliente.get(f"/deudas/{deuda_id}").status_code == 404
    sdb.refresh(cuenta)
    assert cuenta.saldo_actual == D("0")


def test_api2_persona_adelanto_y_errores(api, sdb):
    """API2: persona y adelanto; los errores llegan con su texto y código."""
    cliente, usuario, cuenta = api
    r = cliente.post("/deudas/personas", json={"nombre": "Juan", "monto": "50000", "fecha_acordada": "2027-01-15"})
    assert r.status_code == 201 and r.json()["resumen"]["proximo"]["fecha"] == "2027-01-15"
    persona_id = r.json()["resumen"]["id"]
    r = cliente.patch(f"/deudas/{persona_id}", json={"nombre": "Juan Pérez", "nota": "para el auto"})
    assert (r.json()["resumen"]["nombre"], r.json()["nota"]) == ("Juan Pérez", "para el auto")
    r = cliente.post(f"/deudas/{persona_id}/pagos", json={"monto": "20000"})
    assert D(r.json()["resumen"]["saldo"]) == D("30000")
    r = cliente.post("/deudas/adelantos", json={"nombre": "Galicia", "monto": "100000", "billetera_id": str(cuenta.id)})
    assert r.status_code == 201 and r.json()["fecha_primer_vencimiento"] == "2027-01-01"

    malos = [
        ("post", "/deudas/prestamos", {"nombre": "x", "monto": "0", "cuotas": 3}, 400, errores.MONTO_CERO),
        ("post", "/deudas/personas", {"nombre": "x", "monto": "1", "billetera_id": str(uuid4())}, 404, errores.NO_EXISTE_CUENTA),
        ("get", f"/deudas/{uuid4()}", None, 404, errores.NO_EXISTE_DEUDA),
        ("post", f"/deudas/{persona_id}/cuota-real", {"cuota": "100"}, 400, errores.SOLO_PRESTAMO),
        ("post", f"/deudas/{persona_id}/cuotas/1/no-pagada", None, 400, errores.CUOTA_NO_EXISTE),
        ("delete", f"/deudas/{persona_id}/movimientos/{uuid4()}", None, 404, errores.NO_EXISTE_MOVIMIENTO),
    ]
    for metodo, ruta, cuerpo, codigo, texto in malos:
        kwargs = {"json": cuerpo} if cuerpo is not None else {}
        r = getattr(cliente, metodo)(ruta, **kwargs)
        assert (r.status_code, r.json()["error"]["message"]) == (codigo, texto), ruta


def test_api3_otra_persona_no_ve_la_deuda(api, sdb, monkeypatch):
    """API3: una deuda de otra persona da 404."""
    cliente, _usuario, _cuenta = api
    deuda_id = cliente.post("/deudas/personas", json={"nombre": "Ana", "monto": "10"}).json()["resumen"]["id"]
    otro = crear_usuario(sdb, "otro@argentum.com")
    sdb.commit()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: otro)
    assert cliente.get(f"/deudas/{deuda_id}").status_code == 404
    assert cliente.delete(f"/deudas/{deuda_id}").status_code == 404


def test_api4_transaccion_de_deuda_se_cambia_desde_deudas(api, sdb):
    """API4: en Transacciones solo cambia la descripción; monto y borrar van por Deudas."""
    cliente, usuario, cuenta = api
    cliente.post("/deudas/personas", json={"nombre": "Ana", "monto": "5000", "billetera_id": str(cuenta.id)})
    tx = txs_de_usuario(sdb, usuario)[0]
    r = cliente.patch(f"/transacciones/{tx.id}", json={"monto": "1"})
    assert (r.status_code, r.json()["error"]["message"]) == (400, transaccion_de_grupo.TEXTO_DEUDA_EDITAR)
    r = cliente.delete(f"/transacciones/{tx.id}")
    assert (r.status_code, r.json()["error"]["message"]) == (400, transaccion_service.TEXTO_DEUDA_ELIMINAR)
    r = cliente.patch(f"/transacciones/{tx.id}", json={"descripcion": "Plata de Ana"})
    assert r.status_code == 200 and r.json()["descripcion"] == "Plata de Ana"


def test_api5_textos_cumplen_las_reglas_de_la_web():
    """API5: todos los textos de error de deudas y de Transacciones pasan problemas_texto_web."""
    textos = list(errores.TODOS) + [
        transaccion_de_grupo.TEXTO_DEUDA_EDITAR,
        transaccion_service.TEXTO_DEUDA_ELIMINAR,
    ]
    assert len(set(errores.TODOS)) == len(errores.TODOS) == 54
    assert {t: problemas_texto_web(t) for t in textos if problemas_texto_web(t)} == {}
