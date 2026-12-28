# -*- coding: utf-8 -*-
"""
Débito automático de la tarjeta y lo que ya estaba vencido al prenderlo (28/12/2026).

Regla: solo no anota nunca lo que ya había vencido. Al prenderlo se pregunta: lo que el banco ya cobró se anota,
cada resumen en su día; lo demás sigue siendo deuda de su resumen hasta que la persona lo pague.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
import random

import pytest
from fastapi.testclient import TestClient

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.usuario import Moneda
from app.services import pagos_proximos_service
from app.utils.cuotas import monto_efectivo_cuota
from tests.reloj import fijar_hoy
from tests.test_debito_automatico_tarjeta import (  # noqa: F401  (fixtures compartidas)
    _varios_saldos,
    avisos,
    correr,
    pagos,
    prender,
)
from tests.test_dolares_pagados_con_pesos import Mixta
from tests.test_pago_parcial_un_pago import DICIEMBRE, NOVIEMBRE, OCTUBRE, Vida
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    _sqlite_compat,
    db,
    e,
    entorno,
)

ENERO = 3
ARS, USD = Moneda.ARS, Moneda.USD


def anotados(v):
    return [(D(p.monto), p.fecha) for p in pagos(v)]


@pytest.fixture
def v(db, e, monkeypatch):  # noqa: F811
    """Octubre (50.000) y noviembre (60.000) ya vencieron y nunca se marcaron; diciembre (70.000) está por llegar."""
    vida = Vida(db, e)
    for resumen, monto in ((OCTUBRE, "50000"), (NOVIEMBRE, "60000"), (DICIEMBRE, "70000")):
        vida.comprar(resumen, monto)
    fijar_hoy(monkeypatch, vida.vencs[NOVIEMBRE] + timedelta(days=2))
    return vida


@pytest.fixture
def web(v, e):  # noqa: F811
    app.dependency_overrides[get_db] = lambda: v.db
    app.dependency_overrides[get_current_user] = lambda: e["usuario"]
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("modo, anota", [("total", "70000"), ("minimo", "7000")])
@pytest.mark.parametrize("respuesta", [None, "pendientes"])
def test_solo_anota_el_resumen_que_llega(v, monkeypatch, modo, anota, respuesta):
    prender(v, debito_automatico_monto=modo, debito_automatico_vencidos=respuesta)
    assert (pagos(v), v.deuda()) == ([], D(180000))
    venc = v.vencs[DICIEMBRE]
    assert correr(v, monkeypatch, venc) == 1
    assert correr(v, monkeypatch, venc + timedelta(days=1)) == 0
    assert (anotados(v), v.deuda()) == ([(D(anota), venc)], D(180000) - D(anota))
    sin_pagar = sorted(c.fecha_vencimiento for c in v.cuotas() if not c.pagada)
    assert sin_pagar == [v.vencs[OCTUBRE], v.vencs[NOVIEMBRE]]


def test_ya_me_los_cobro_los_anota_cada_uno_en_su_dia(v, monkeypatch):
    prender(v, debito_automatico_vencidos="cobrados")
    esperado = [(D(50000), v.vencs[OCTUBRE]), (D(60000), v.vencs[NOVIEMBRE])]
    assert (anotados(v), v.deuda(), v.salio(), avisos(v)) == (esperado, D(70000), D(110000), [])
    # Guardar otra vez (doble toque) no los repite
    prender(v, debito_automatico_vencidos="cobrados")
    assert anotados(v) == esperado
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    assert (anotados(v), v.deuda()) == ([*esperado, (D(70000), v.vencs[DICIEMBRE])], 0)
    v.editar(pagos(v)[0], "52000")  # se corrige como cualquier pago
    assert (v.salio(), v.deuda()) == (D(182000), 0)


def test_la_pregunta_por_la_web(v, web):
    ruta = f"/tarjetas/{v.tarjeta.id}"
    lista = web.get(f"{ruta}/vencidos-sin-pagar").json()
    assert lista == [
        {"vencimiento": v.vencs[OCTUBRE].isoformat(), "moneda": "ARS", "monto": 50000},
        {"vencimiento": v.vencs[NOVIEMBRE].isoformat(), "moneda": "ARS", "monto": 60000},
    ]
    assert web.get(f"{ruta}/vencidos-sin-pagar?dolares=otra").status_code == 422
    assert web.put(ruta, json={"debito_automatico": True, "debito_automatico_vencidos": "quizas"}).status_code == 422
    r = web.put(ruta, json={"debito_automatico": True, "debito_automatico_billetera_id": str(v.cuenta.id),
                            "debito_automatico_vencidos": "cobrados"})
    assert r.status_code == 200, r.text
    assert "debito_automatico_vencidos" not in r.json() and "debito_automatico_desde" not in r.json()
    assert web.get(f"{ruta}/vencidos-sin-pagar").json() == []
    assert v.deuda() == D(70000)


def test_sin_prenderlo_la_respuesta_no_anota_nada(v):
    prender(v, debito_automatico=False, debito_automatico_vencidos="cobrados")
    assert (pagos(v), v.deuda()) == ([], D(180000))


def test_pagado_en_parte_antes_de_prenderlo(v, monkeypatch, web):
    v.pagar(OCTUBRE, "30000")
    lista = web.get(f"/tarjetas/{v.tarjeta.id}/vencidos-sin-pagar").json()
    assert [x["monto"] for x in lista] == [20000, 60000]
    prender(v)
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    assert (anotados(v)[-1], v.deuda()) == ((D(70000), v.vencs[DICIEMBRE]), D(80000))


@pytest.mark.parametrize("a_mano, queda", [("80000", "30000"), ("50000", "60000"), ("110000", "0"), ("1", "109999")])
def test_pagar_lo_viejo_a_mano_no_toca_el_que_llega(v, monkeypatch, a_mano, queda):
    """Paga parte de lo viejo: va primero al resumen más viejo, y el débito del nuevo sigue siendo el suyo."""
    prender(v)
    v.pagar(NOVIEMBRE, a_mano)
    assert v.deuda() == D(180000) - D(a_mano)
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    assert (anotados(v)[-1], v.deuda()) == ((D(70000), v.vencs[DICIEMBRE]), D(queda))


def test_corregir_y_borrar_el_pago_que_se_anoto_solo(v, monkeypatch):
    prender(v)
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    (pago,) = pagos(v)
    v.editar(pago, "65000")
    assert (v.deuda(), v.salio(), v.diferencia(pago)) == (D(115000), D(65000), 0)
    v.editar(pago, "70000")
    assert (v.deuda(), v.salio(), v.diferencia(pago)) == (D(110000), D(70000), 0)
    v.editar(pago, "180000")  # el banco le cobró todo junto
    assert (v.deuda(), v.salio(), v.diferencia(pago)) == (0, D(180000), 0)
    v.editar(pago, "70000")
    assert (v.deuda(), v.salio()) == (D(110000), D(70000))
    v.borrar(pagos(v)[0])
    assert (v.deuda(), v.salio()) == (D(180000), 0)
    assert all(not c.pagada for c in v.cuotas())


def test_borrar_el_pago_a_mano_no_mueve_el_automatico(v, monkeypatch):
    prender(v)
    a_mano = v.pagar(NOVIEMBRE, "80000")
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    v.borrar(a_mano)
    assert (v.deuda(), v.salio()) == (D(110000), D(70000))
    assert [c.fecha_vencimiento for c in v.cuotas() if c.pagada] == [v.vencs[DICIEMBRE]]


def test_borrar_una_compra_ya_pagada(v, monkeypatch):
    otra = v.comprar(DICIEMBRE, "5000", dias=1)
    prender(v)
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    assert (anotados(v), v.deuda()) == ([(D(75000), v.vencs[DICIEMBRE])], D(110000))
    v.borrar(otra)
    assert v.deuda() == D(110000)


@pytest.mark.parametrize("devuelven, anota, queda", [("30000", "40000", "50000"), ("80000", None, "40000")])
def test_con_una_devolucion_en_un_resumen_viejo(db, e, monkeypatch, devuelven, anota, queda):  # noqa: F811
    """La plata a favor de un resumen viejo baja el que llega, como en el banco."""
    v = Vida(db, e)
    vieja = v.comprar(OCTUBRE, "50000")
    v.comprar(DICIEMBRE, "70000")
    v.reintegro(vieja, devuelven if D(devuelven) <= 50000 else "50000",
                dia=v.vencs[NOVIEMBRE] - timedelta(days=20))
    if D(devuelven) > 50000:
        otra = v.comprar(DICIEMBRE, "30000", dias=1)
        v.reintegro(otra, "30000", dia=v.vencs[NOVIEMBRE] - timedelta(days=20))
    fijar_hoy(monkeypatch, v.vencs[NOVIEMBRE] + timedelta(days=2))
    prender(v)
    antes = v.deuda()
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    pagado = sum((m for m, _dia in anotados(v)), D(0))
    assert pagado <= antes and v.deuda() == antes - pagado
    assert [c.pagada for c in v.cuotas() if c.fecha_vencimiento == v.vencs[OCTUBRE] and monto_efectivo_cuota(c) > 0] == [False]


def test_apagar_y_volver_a_prender_pregunta_por_lo_nuevo(v, monkeypatch, web):
    prender(v, debito_automatico_vencidos="cobrados")
    prender(v, debito_automatico=False)
    fijar_hoy(monkeypatch, v.vencs[DICIEMBRE] + timedelta(days=5))
    assert [x["monto"] for x in web.get(f"/tarjetas/{v.tarjeta.id}/vencidos-sin-pagar").json()] == [70000]
    prender(v)
    v.comprar(ENERO, "9000")
    correr(v, monkeypatch, v.vencs[ENERO])
    assert (anotados(v)[-1], v.deuda()) == ((D(9000), v.vencs[ENERO]), D(70000))


def test_lo_viejo_sigue_descontado_de_la_plata_libre(v, e, monkeypatch):  # noqa: F811
    prender(v)
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    hoy = v.vencs[DICIEMBRE] + timedelta(days=1)
    fijar_hoy(monkeypatch, hoy)

    def libre():
        r = pagos_proximos_service.calcular_disponible_libre(v.db, e["usuario"], date(2027, 1, 5), hoy)
        return D(str(r["ars"]["saldo_disponible"]))

    con_deuda = libre()
    v.pagar(NOVIEMBRE, "110000")
    assert (v.deuda(), libre()) == (0, con_deuda)  # pagarlo no cambia lo libre: ya estaba descontado


# ---------------------------------------------------------------- Dólares

@pytest.fixture
def m(db, e, monkeypatch):  # noqa: F811
    vida = Mixta(db, e)
    for resumen, monto, venta in ((OCTUBRE, "10", "1000"), (NOVIEMBRE, "20", "1100"), (DICIEMBRE, "30", "1200")):
        vida.comprar(resumen, monto)
        vida.dolar(vida.vencs[resumen], venta)
    fijar_hoy(monkeypatch, vida.vencs[NOVIEMBRE] + timedelta(days=2))
    return vida


@pytest.mark.parametrize("dolares, pesos, propios", [("pesos", "41600", "0"), ("dolares", "0", "30"), ("no", "0", "0")])
def test_dolares_vencidos_que_ya_cobraron(m, dolares, pesos, propios):
    prender(m, debito_automatico_billetera_id=m.pesos.id, debito_automatico_dolares=dolares,
            debito_automatico_vencidos="cobrados")
    assert (m.salieron_pesos(), m.salio()) == (D(pesos), D(propios))
    assert m.deuda() == (60 if dolares == "no" else 30)


def test_empezar_a_anotar_los_dolares_despues(m, monkeypatch):
    """Lo prendió sin los dólares; al sumarlos, los que ya vencieron tampoco se anotan solos."""
    prender(m, debito_automatico_billetera_id=m.pesos.id, debito_automatico_dolares="no")
    fijar_hoy(monkeypatch, m.vencs[NOVIEMBRE] + timedelta(days=4))
    prender(m, debito_automatico_dolares="dolares")
    correr(m, monkeypatch, m.vencs[DICIEMBRE])
    assert (m.salio(), m.deuda()) == (D(30), D(30))


def test_dolares_viejos_quedan_en_dolares_y_los_nuevos_en_pesos(m, monkeypatch):
    prender(m, debito_automatico_billetera_id=m.pesos.id)
    correr(m, monkeypatch, m.vencs[DICIEMBRE])
    assert (m.salieron_pesos(), m.deuda()) == (D("46800"), D(30))
    assert m.gastos() == (D("46800"), D(30))


# ---------------------------------------------------------------- Vidas al azar

@pytest.mark.parametrize("semilla", range(40))
def test_vidas_al_azar(db, e, monkeypatch, semilla):  # noqa: F811
    """Lo que se debe más lo que salió da siempre lo comprado, y deshacer todo vuelve al principio."""
    azar = random.Random(semilla)
    v = Vida(db, e)
    comprado = D(0)
    for resumen in (OCTUBRE, NOVIEMBRE, DICIEMBRE, ENERO):
        for dias in range(azar.randint(0, 2)):
            monto = D(azar.randint(100, 9_000_000)) / 100
            v.comprar(resumen, monto, dias=dias)
            comprado += monto
    fijar_hoy(monkeypatch, v.vencs[NOVIEMBRE] + timedelta(days=2))
    vieja = v.deuda() - sum((D(monto_efectivo_cuota(c)) for c in v.cuotas() if c.fecha_vencimiento > v.vencs[NOVIEMBRE]), D(0))
    if vieja > 1000 and azar.random() < 0.5:  # ya había pagado una parte antes de prenderlo
        v.pagar(NOVIEMBRE, D(azar.randint(1, 1000)))
        vieja = v.deuda() - sum((D(monto_efectivo_cuota(c)) for c in v.cuotas() if c.fecha_vencimiento > v.vencs[NOVIEMBRE]), D(0))
    prender(v)
    if vieja > 1 and azar.random() < 0.6:
        v.pagar(NOVIEMBRE, D(azar.randint(1, int(vieja))))
        vieja = v.deuda() - sum((D(monto_efectivo_cuota(c)) for c in v.cuotas() if c.fecha_vencimiento > v.vencs[NOVIEMBRE]), D(0))
    for resumen in (DICIEMBRE, ENERO):
        correr(v, monkeypatch, v.vencs[resumen])
        assert v.deuda() + v.salio() == comprado
    assert v.deuda() == vieja
    fijar_hoy(monkeypatch, v.vencs[ENERO] + timedelta(days=1))
    while pagos(v):
        v.borrar(azar.choice(pagos(v)))
        assert v.deuda() + v.salio() == comprado
    assert (v.deuda(), v.salio()) == (comprado, 0)
    assert all(not c.pagada for c in v.cuotas())


def test_la_tarjeta_avisa_que_lo_vencido_se_paga_a_mano(v, monkeypatch, web):
    """El aviso sale solo con el débito prendido y mientras quede algo de antes; lo nuevo que resta no cuenta."""
    def avisa():
        return web.get(f"/tarjetas/{v.tarjeta.id}/resumen").json()["vencido_a_mano"]

    assert avisa() is False
    prender(v, debito_automatico_monto="minimo", debito_automatico_vencidos="pendientes")
    assert avisa() is True
    v.pagar(NOVIEMBRE, "109999")
    assert avisa() is True
    v.pagar(NOVIEMBRE, "1")
    assert avisa() is False
    correr(v, monkeypatch, v.vencs[DICIEMBRE])
    fijar_hoy(monkeypatch, v.vencs[DICIEMBRE] + timedelta(days=2))
    assert (v.deuda(), avisa()) == (D(63000), False)
    prender(v, debito_automatico=False)
    assert avisa() is False
