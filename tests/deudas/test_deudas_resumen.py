"""
7.1 T0 — Resumen único de deudas, tasa estimada y API de solo lectura.

Escenario (hoy 16/12/2026):
- Banco Nación: $ 1.000.000 en 12 cuotas, TNA 66% estimada, primera cuota el 10/10/2026.
  Pagó la 1; la 2 (10/11) y la 3 (10/12) están atrasadas; la 4 (10/01) entra en los próximos
  30 días; un pago con fecha futura (cuota 5) todavía no cuenta.
- Juan (te debe): le prestó $ 50.000, devolvió $ 20.000, quedó en devolver el 20/12.
- Mi viejo (le debe): USD 500, sin fecha.
- Ana (te debe): devolvió más de lo anotado (saldo -2.000): se muestra y no resta del total.
- Una deuda saldada y una de otra persona no aparecen.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.deuda import (
    EstadoDeuda,
    OrigenTasaDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.models.tasa_entidad import TasaEntidad
from app.models.usuario import Moneda
from app.services.deudas import resumen_deudas
from app.services.deudas.resumen import resumir_deuda
from app.services.deudas.tasas import tasa_estimada
from app.services.tasas_service import (
    CLAVE_ADELANTOS_CUENTA_CORRIENTE,
    CLAVE_PRESTAMOS_PERSONALES,
    FUENTE_CREDITO_BCRA,
)
from app.utils.fecha import TZ_ARGENTINA
from tests.deudas.ayuda_deudas import crear_deuda, crear_movimiento, crear_usuario
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 16)
D = Decimal
ALTA = TipoMovimientoDeuda.ALTA
PAGO = TipoMovimientoDeuda.PAGO


def _escenario(db):
    usuario = crear_usuario(db)
    otro = crear_usuario(db, "otro@argentum.com")
    banco = crear_deuda(
        db, usuario, capital=D("1000000"), cantidad_cuotas=12, tna=D("66"),
        origen_tasa=OrigenTasaDeuda.ESTIMADA, fecha_primer_vencimiento=date(2026, 10, 10),
    )
    crear_movimiento(db, banco, ALTA, "1000000", date(2026, 9, 10))
    crear_movimiento(db, banco, PAGO, "61029.23", date(2026, 10, 10), costo="66550", numero_cuota=1)
    crear_movimiento(db, banco, PAGO, "70000", date(2027, 2, 10), costo="50000", numero_cuota=5)
    juan = crear_deuda(
        db, usuario, sentido=SentidoDeuda.TE_DEBEN, tipo=TipoDeuda.PERSONA, nombre="Juan",
        clave_persona="juan", fecha_inicio=date(2026, 11, 1), fecha_acordada=date(2026, 12, 20),
    )
    crear_movimiento(db, juan, ALTA, "50000", date(2026, 11, 1))
    crear_movimiento(db, juan, PAGO, "20000", date(2026, 12, 1))
    viejo = crear_deuda(
        db, usuario, tipo=TipoDeuda.PERSONA, nombre="Mi viejo", clave_persona="mi viejo",
        moneda=Moneda.USD, fecha_inicio=date(2026, 8, 1),
    )
    crear_movimiento(db, viejo, ALTA, "500", date(2026, 8, 1))
    ana = crear_deuda(
        db, usuario, sentido=SentidoDeuda.TE_DEBEN, tipo=TipoDeuda.PERSONA, nombre="Ana",
        clave_persona="ana", fecha_inicio=date(2026, 11, 5),
    )
    crear_movimiento(db, ana, ALTA, "10000", date(2026, 11, 5))
    crear_movimiento(db, ana, PAGO, "12000", date(2026, 12, 5))
    saldada = crear_deuda(db, usuario, nombre="Ualá", estado=EstadoDeuda.SALDADA)
    crear_movimiento(db, saldada, ALTA, "1000", date(2026, 9, 1))
    ajena = crear_deuda(db, otro, nombre="Galicia")
    crear_movimiento(db, ajena, ALTA, "999", date(2026, 9, 1))
    db.commit()
    return usuario, banco, juan


def test_r1_lo_que_debes_y_te_deben(sdb):
    """R1: saldos, cuotas, atraso, situación y totales por moneda."""
    usuario, banco, _juan = _escenario(sdb)
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert [d.nombre for d in res.debes] == ["Mi viejo", "Banco Nación"]
    assert [d.nombre for d in res.te_deben] == ["Juan", "Ana"]
    nacion = res.debes[1]
    assert nacion.id == banco.id
    assert nacion.saldo == D("938970.77")
    assert nacion.falta_pagar == D("1347165.21")
    assert (nacion.cantidad_cuotas, nacion.cuotas_pagas, nacion.cuotas_atrasadas) == (12, 1, 2)
    assert (nacion.dias_atraso, nacion.situacion_bcra) == (36, 2)
    assert nacion.es_estimado is True
    assert nacion.proximo.numero_cuota == 2
    assert nacion.proximo.monto == D("126874.34")
    assert nacion.proximo.atrasado is True
    assert res.debes[0].saldo == D("500")
    assert res.debes[0].situacion_bcra is None and res.debes[0].proximo is None
    assert res.te_deben[0].saldo == D("30000")
    assert res.te_deben[1].saldo == D("-2000")
    assert res.total_debes == {"USD": D("500"), "ARS": D("938970.77")}
    assert res.total_te_deben == {"ARS": D("30000")}
    assert res.con_atraso == 1


def test_r2_pagos_proximos_en_orden(sdb):
    """R2: atrasados primero por fecha, después lo que vence en 30 días (pagos y cobros)."""
    usuario, _banco, juan = _escenario(sdb)
    res = resumen_deudas(sdb, usuario.id, HOY)
    vistos = [(p.nombre, p.numero_cuota, p.fecha, p.monto, p.atrasado) for p in res.pagos_proximos]
    assert vistos == [
        ("Banco Nación", 2, date(2026, 11, 10), D("126874.34"), True),
        ("Banco Nación", 3, date(2026, 12, 10), D("126130.69"), True),
        ("Juan", None, date(2026, 12, 20), D("30000"), False),
        ("Banco Nación", 4, date(2027, 1, 10), D("125346.13"), False),
    ]
    assert res.pagos_proximos[2].deuda_id == juan.id
    assert res.pagos_proximos[2].sentido == "te_deben"
    # Con más horizonte entra la cuota 5 (el pago con fecha futura no la da por paga)
    largo = resumen_deudas(sdb, usuario.id, HOY, horizonte_dias=60)
    assert [p.numero_cuota for p in largo.pagos_proximos if p.nombre == "Banco Nación"] == [2, 3, 4, 5]


def test_r3_sin_deudas_y_deuda_ya_devuelta(sdb):
    """R3: sin deudas todo vacío; un préstamo devuelto entero ya terminó y no aparece (T1)."""
    usuario = crear_usuario(sdb)
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert (res.debes, res.te_deben, res.pagos_proximos, res.con_atraso) == ([], [], [], 0)
    assert (res.total_debes, res.total_te_deben) == ({}, {})
    deuda = crear_deuda(
        sdb, usuario, capital=D("120000"), cantidad_cuotas=3, tna=D("0"),
        origen_tasa=OrigenTasaDeuda.SIN_COSTO, fecha_primer_vencimiento=date(2026, 10, 1),
    )
    crear_movimiento(sdb, deuda, ALTA, "120000", date(2026, 9, 1))
    crear_movimiento(sdb, deuda, PAGO, "120000", date(2026, 10, 1))
    sdb.commit()
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert (res.debes, res.pagos_proximos, res.total_debes) == ([], [], {})
    una = resumir_deuda(deuda, HOY)
    assert una.saldo == D("0")
    assert (una.falta_pagar, una.proximo, una.es_estimado) == (D("0"), None, False)


def _tasas(db):
    """22 días de préstamos personales (60 a 81), uno viejo, uno futuro y uno de adelantos."""
    def fila(clave, tna, dia):
        db.add(TasaEntidad(
            fuente=FUENTE_CREDITO_BCRA, clave=clave, tna=D(tna), fecha_dato=dia,
            fecha_consulta=datetime.combine(dia, time(10, 0), tzinfo=TZ_ARGENTINA),
        ))
    for i in range(22):
        fila(CLAVE_PRESTAMOS_PERSONALES, str(60 + i), date(2026, 11, 25) + timedelta(days=i))
    fila(CLAVE_PRESTAMOS_PERSONALES, "10", date(2026, 10, 1))
    fila(CLAVE_PRESTAMOS_PERSONALES, "999", date(2026, 12, 17))
    fila(CLAVE_ADELANTOS_CUENTA_CORRIENTE, "30", date(2026, 12, 15))
    db.commit()


def test_r4_tasa_estimada_mediana_de_los_ultimos_20(sdb):
    """
    R4: mediana de los últimos 20 días con dato (45 días); persona 0; sin dato None. El
    descubierto usa préstamos personales, no adelantos a empresas (T3, decisión A del 17/12).
    """
    assert tasa_estimada(sdb, TipoDeuda.PRESTAMO, HOY) is None
    _tasas(sdb)
    assert tasa_estimada(sdb, TipoDeuda.PRESTAMO, HOY) == D("71.5000")
    assert tasa_estimada(sdb, TipoDeuda.ADELANTO_SUELDO, HOY) == D("71.5000")
    assert tasa_estimada(sdb, TipoDeuda.DESCUBIERTO, HOY) == D("71.5000")
    assert tasa_estimada(sdb, TipoDeuda.PERSONA, HOY) == D("0")


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"api{uuid4().hex[:6]}@argentum.com")
    sdb.commit()
    fijar_hoy(monkeypatch, HOY)
    # monkeypatch devuelve los reemplazos que otros tests dejaron puestos al importarse.
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    yield TestClient(app), usuario


def test_r5_api_resumen_y_cuota_estimada(api, sdb):
    """R5: GET /deudas/resumen y GET /deudas/cuota-estimada (con y sin dato del BCRA)."""
    cliente, usuario = api
    vacio = cliente.get("/deudas/resumen")
    assert vacio.status_code == 200
    assert vacio.json()["debes"] == [] and vacio.json()["hoy"] == "2026-12-16"
    sin_dato = cliente.get("/deudas/cuota-estimada", params={"monto": 1000000, "cuotas": 12})
    assert sin_dato.json() == {
        "hay_dato": False, "cuota": None, "total": None, "costo_total": None, "tna": None,
        "es_estimado": True,
    }
    _tasas(sdb)
    con_dato = cliente.get("/deudas/cuota-estimada", params={"monto": 1000000, "cuotas": 12}).json()
    assert con_dato["hay_dato"] is True
    assert (D(con_dato["cuota"]), D(con_dato["total"]), D(con_dato["costo_total"])) == (
        D("131517.22"), D("1517948.43"), D("517948.43")
    )
    assert D(con_dato["tna"]) == D("71.5")
    for params in ({"monto": 0, "cuotas": 12}, {"monto": 1000, "cuotas": 0},
                   {"monto": 1000, "cuotas": 121}):
        assert cliente.get("/deudas/cuota-estimada", params=params).status_code == 422
    deuda = crear_deuda(sdb, usuario, tipo=TipoDeuda.PERSONA, nombre="Juan", clave_persona="juan")
    crear_movimiento(sdb, deuda, ALTA, "5000", date(2026, 12, 1))
    sdb.commit()
    datos = cliente.get("/deudas/resumen").json()
    assert [(d["nombre"], D(d["saldo"])) for d in datos["debes"]] == [("Juan", D("5000"))]
    assert {k: D(v) for k, v in datos["total_debes"].items()} == {"ARS": D("5000")}
