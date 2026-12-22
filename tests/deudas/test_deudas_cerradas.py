"""
7.1 T7a — GET /deudas/cerradas: las deudas que ya terminaron salen del resumen y se ven acá, con
su total y su cierre; desde el detalle se deshace un pago mal anotado y la deuda vuelve al
resumen. Un préstamo con todo pago cuenta como cerrado; un descubierto, nunca; lo de otra
persona no se ve.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.deuda import Deuda, EstadoDeuda, SentidoDeuda, TipoDeuda
from app.services.deudas.cerradas import deudas_cerradas
from tests.deudas.ayuda_debes import banco_intereses, cuenta_libre, tasa_bcra
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 21)
D = Decimal


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"tc{uuid4().hex[:6]}@argentum.com")
    cuenta = cuenta_libre(sdb, usuario, saldo="100000")
    categorias(sdb)
    banco_intereses(sdb)
    tasa_bcra(sdb, "60", HOY)
    sdb.commit()
    fijar_hoy(monkeypatch, HOY)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    yield TestClient(app), usuario, cuenta


def _prestar(cliente, cuenta, nombre: str, monto: str) -> str:
    r = cliente.post("/deudas/te-deben", json={
        "nombre": nombre, "monto": monto, "billetera_id": str(cuenta.id),
    })
    assert r.status_code == 201, r.text
    return r.json()["resumen"]["id"]


def test_tcer1_saldada_y_perdonada_con_total_y_cierre(api, sdb):
    """TCER1: activa no aparece; saldada y perdonada sí, la más nueva primero."""
    cliente, _usuario, cuenta = api
    assert cliente.get("/deudas/cerradas").json() == []
    juan = _prestar(cliente, cuenta, "Juan", "20000")
    _prestar(cliente, cuenta, "Juan", "5000")
    ana = _prestar(cliente, cuenta, "Ana", "7000")
    assert cliente.get("/deudas/cerradas").json() == []

    r = cliente.post(f"/deudas/{juan}/pagos", json={"monto": "25000", "fecha": "2026-12-20"})
    assert r.status_code == 201 and r.json()["estado"] == "saldada"
    assert cliente.post(f"/deudas/{ana}/perdonar", json={}).status_code == 200
    cerradas = cliente.get("/deudas/cerradas").json()
    assert {(c["nombre"], c["estado"], D(c["monto"]), c["fecha_cierre"]) for c in cerradas} == {
        ("Juan", "saldada", D("25000"), "2026-12-21"),
        ("Ana", "perdonada", D("7000"), "2026-12-21"),
    }
    sdb.get(Deuda, sdb.query(Deuda).filter(Deuda.nombre == "Ana").one().id).fecha_cierre = date(
        2026, 12, 1
    )
    sdb.commit()
    assert [c["nombre"] for c in cliente.get("/deudas/cerradas").json()] == ["Juan", "Ana"]


def test_tcer2_deshacer_un_pago_la_devuelve_al_resumen(api, sdb):
    """TCER2: borrar el pago desde el detalle de una cerrada la reabre con su saldo."""
    cliente, _usuario, cuenta = api
    juan = _prestar(cliente, cuenta, "Juan", "20000")
    cliente.post(f"/deudas/{juan}/pagos", json={"monto": "20000"})
    detalle = cliente.get(f"/deudas/{juan}").json()
    pago = next(m["id"] for m in detalle["movimientos"] if m["tipo"] == "pago")
    r = cliente.delete(f"/deudas/{juan}/movimientos/{pago}")
    assert r.status_code == 200 and r.json()["estado"] == "activa"
    assert cliente.get("/deudas/cerradas").json() == []
    assert D(cliente.get("/deudas/resumen").json()["total_te_deben"]["ARS"]) == D("20000")
    sdb.refresh(cuenta)
    assert cuenta.saldo_actual == D("80000")


def test_tcer3_prestamo_terminado_descubierto_y_otra_persona(api, sdb):
    """TCER3: préstamo con todo pago entra como saldado; descubierto y lo ajeno, no."""
    cliente, usuario, cuenta = api
    r = cliente.post("/deudas/prestamos", json={
        "nombre": "Banco Nación", "monto": "30000", "cuotas": 3, "billetera_id": str(cuenta.id),
        "fecha": "2026-08-20",
    })
    assert r.status_code == 201, r.text
    r = cliente.post("/deudas/prestamos", json={
        "nombre": "Mercado Pago", "monto": "30000", "cuotas": 12, "fecha": "2026-08-20",
    })
    assert r.status_code == 201, r.text
    sdb.add(Deuda(
        id=uuid4(), usuario_id=usuario.id, sentido=SentidoDeuda.DEBES,
        tipo=TipoDeuda.DESCUBIERTO, estado=EstadoDeuda.ACTIVA, nombre="Galicia",
        moneda=cuenta.moneda, billetera_id=cuenta.id, fecha_inicio=HOY,
    ))
    otra = crear_usuario(sdb, "otra@argentum.com")
    sdb.add(Deuda(
        id=uuid4(), usuario_id=otra.id, sentido=SentidoDeuda.TE_DEBEN, tipo=TipoDeuda.PERSONA,
        estado=EstadoDeuda.SALDADA, nombre="Leo", clave_persona="leo", moneda=cuenta.moneda,
        fecha_inicio=HOY, fecha_cierre=HOY,
    ))
    sdb.commit()
    cerradas = cliente.get("/deudas/cerradas").json()
    assert [(c["nombre"], c["estado"], c["fecha_cierre"]) for c in cerradas] == [
        ("Banco Nación", "saldada", "2026-11-20")
    ]
    assert D(cerradas[0]["monto"]) == D("30000")
    assert deudas_cerradas(sdb, usuario.id, HOY, limite=0) == []
