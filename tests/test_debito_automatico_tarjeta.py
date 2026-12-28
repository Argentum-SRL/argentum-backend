# -*- coding: utf-8 -*-
"""
Débito automático de la tarjeta (28/12/2026): opción por tarjeta, apagada por defecto.

Prendida, el día del vencimiento el pago se anota solo, una sola vez, y se corrige o se borra como cualquier pago.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.billetera import Billetera, EstadoBilletera
from app.models.notificacion import Notificacion
from app.models.tarjeta_credito import EstadoTarjeta
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.schemas.tarjeta_credito import TarjetaCreditoUpdate
from app.services import (
    debito_automatico_service,
    resumen_tarjeta_service,
    tarjeta_service,
    vencimiento_tarjeta_service,
)
from app.services.textos_avisos_web import texto_debito_automatico
from tests.reloj import fijar_hoy
from tests.test_dolares_pagados_con_pesos import Mixta
from tests.test_pago_parcial_un_pago import ANIO, NOVIEMBRE, OCTUBRE, Vida
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    _sqlite_compat,
    db,
    e,
    entorno,
)


@pytest.fixture(autouse=True)
def _varios_saldos(_sqlite_compat, db):  # noqa: F811
    db.execute(text("DROP INDEX uq_saldos_arrastrados_tarjeta_resumen_moneda_activo"))
    db.commit()


def prender(v, **cambios):
    """Como desde la web, el mismo día que está fijado."""
    datos = {"debito_automatico": True, **cambios}
    return tarjeta_service.actualizar_tarjeta(v.db, v.uid, v.tarjeta.id, TarjetaCreditoUpdate(**datos))


def pagos(v):
    v.db.expire_all()
    return v.db.scalars(select(Transaccion).where(
        Transaccion.tarjeta_id == v.tarjeta.id, Transaccion.pago_resumen_vencimiento.isnot(None))
        .order_by(Transaccion.fecha, Transaccion.moneda)).all()


def avisos(v):
    return [n.mensaje for n in v.db.scalars(select(Notificacion).where(
        Notificacion.grupo_agrupacion.like("DEBITO_AUTOMATICO%")).order_by(Notificacion.created_at))]


def correr(v, monkeypatch, dia):
    fijar_hoy(monkeypatch, dia)
    return debito_automatico_service.procesar_debitos_automaticos(v.db)


@pytest.fixture
def v(db, e, monkeypatch):  # noqa: F811
    vida = Vida(db, e)
    fijar_hoy(monkeypatch, vida.vencs[OCTUBRE] - timedelta(days=20))
    return vida


def test_apagado_no_hace_nada(v, monkeypatch):
    v.comprar(OCTUBRE, "50000")
    assert v.tarjeta.debito_automatico is False
    assert correr(v, monkeypatch, v.vencs[OCTUBRE]) == 0
    assert (pagos(v), v.deuda(), avisos(v)) == ([], D(50000), [])


def test_total_se_anota_el_dia_del_vencimiento_una_sola_vez(v, monkeypatch):
    prender(v)
    v.comprar(OCTUBRE, "50000")
    v.comprar(NOVIEMBRE, "7000")
    venc = v.vencs[OCTUBRE]
    assert correr(v, monkeypatch, venc - timedelta(days=1)) == 0
    assert correr(v, monkeypatch, venc) == 1
    assert correr(v, monkeypatch, venc) == 0
    assert correr(v, monkeypatch, venc + timedelta(days=1)) == 0
    (pago,) = pagos(v)
    assert (pago.monto, pago.fecha, pago.pago_resumen_vencimiento, pago.billetera_id) == (
        D(50000), venc, venc, v.cuenta.id)
    assert (v.salio(), v.deuda()) == (D(50000), D(7000))
    (aviso,) = avisos(v)
    assert aviso.startswith("Se anotó el pago de tu ") and "$50.000" in aviso and "Si no fue así, borralo." in aviso


def test_borrado_no_se_vuelve_a_anotar(v, monkeypatch):
    prender(v)
    v.comprar(OCTUBRE, "50000")
    venc = v.vencs[OCTUBRE]
    correr(v, monkeypatch, venc)
    v.borrar(pagos(v)[0])
    for dias in (0, 1, 5):
        assert correr(v, monkeypatch, venc + timedelta(days=dias)) == 0
    assert (pagos(v), v.deuda(), v.salio()) == ([], D(50000), 0)


def test_el_servidor_estuvo_apagado_y_se_pone_al_dia(v, monkeypatch):
    prender(v)
    v.comprar(OCTUBRE, "50000")
    v.comprar(NOVIEMBRE, "7000")
    assert correr(v, monkeypatch, v.vencs[NOVIEMBRE] + timedelta(days=3)) == 2
    assert [(p.monto, p.fecha) for p in pagos(v)] == [
        (D(50000), v.vencs[OCTUBRE]), (D(7000), v.vencs[NOVIEMBRE])]
    assert (v.deuda(), len(avisos(v))) == (0, 2)


def test_prenderlo_no_paga_lo_que_ya_vencio(v, monkeypatch):
    v.comprar(OCTUBRE, "50000")
    fijar_hoy(monkeypatch, v.vencs[OCTUBRE] + timedelta(days=2))
    prender(v)
    assert correr(v, monkeypatch, v.vencs[OCTUBRE] + timedelta(days=3)) == 0
    assert pagos(v) == []


@pytest.mark.parametrize("ya_pagado, anota", [("20000", "30000"), ("50000", None)])
def test_si_ya_pago_algo_a_mano_anota_lo_que_falta(v, monkeypatch, ya_pagado, anota):
    prender(v)
    v.comprar(OCTUBRE, "50000")
    venc = v.vencs[OCTUBRE]
    fijar_hoy(monkeypatch, venc - timedelta(days=3))
    v.pagar(OCTUBRE, ya_pagado, antes=3)
    assert correr(v, monkeypatch, venc) == (1 if anota else 0)
    assert (v.deuda(), v.salio(), len(avisos(v))) == (0, D(50000), 1 if anota else 0)


def test_minimo_queda_estimado_y_se_corrige(v, monkeypatch):
    prender(v, debito_automatico_monto="minimo")
    v.comprar(OCTUBRE, "50000")
    venc = v.vencs[OCTUBRE]
    minimo = D(resumen_tarjeta_service.calcular_resumen_actual(v.db, v.tarjeta).pago_minimo_estimado)
    assert 0 < minimo < 50000
    assert correr(v, monkeypatch, venc) == 1
    (pago,) = pagos(v)
    assert (pago.monto, v.deuda()) == (minimo, D(50000) - minimo)
    assert "pago mínimo" in avisos(v)[0] and "(estimado)" in avisos(v)[0]
    v.editar(pago, "12345.67")
    assert (v.salio(), v.deuda()) == (D("12345.67"), D(50000) - D("12345.67"))


def test_minimo_no_se_suma_a_un_pago_hecho_a_mano(v, monkeypatch):
    prender(v, debito_automatico_monto="minimo")
    v.comprar(OCTUBRE, "50000")
    venc = v.vencs[OCTUBRE]
    fijar_hoy(monkeypatch, venc - timedelta(days=1))
    v.pagar(OCTUBRE, "1000", antes=1)
    assert correr(v, monkeypatch, venc) == 0
    assert v.salio() == D(1000)


def test_sin_plata_en_la_cuenta_igual_se_anota(v, monkeypatch):
    prender(v)
    v.comprar(OCTUBRE, str(v.inicial + 1000))
    assert correr(v, monkeypatch, v.vencs[OCTUBRE]) == 1
    v.db.refresh(v.cuenta)
    assert v.cuenta.saldo_actual == -1000


def test_resumen_vacio_o_a_favor_no_anota(v, monkeypatch):
    prender(v)
    compra = v.comprar(OCTUBRE, "5000")
    v.reintegro(compra, "5000")
    assert correr(v, monkeypatch, v.vencs[OCTUBRE]) == 0
    assert pagos(v) == []


def test_otra_cuenta_y_cuenta_archivada_despues(v, monkeypatch):
    otra = Billetera(id=uuid4(), usuario_id=v.uid, nombre="Mercado Pago", moneda=Moneda.ARS, saldo_inicial=D(90000),
                     saldo_actual=D(90000), es_inversion=False, fecha_saldo=ANIO[0], estado=EstadoBilletera.ACTIVA)
    v.db.add(otra)
    v.db.commit()
    prender(v, debito_automatico_billetera_id=otra.id)
    v.comprar(OCTUBRE, "50000")
    v.comprar(NOVIEMBRE, "7000")
    assert correr(v, monkeypatch, v.vencs[OCTUBRE]) == 1
    v.db.refresh(otra)
    assert (otra.saldo_actual, v.salio()) == (D(40000), 0)
    assert "Mercado Pago" in avisos(v)[0]
    # Se archivó la cuenta: no se inventa otra, queda el aviso de resumen sin pagar
    otra.estado = EstadoBilletera.ARCHIVADA
    v.db.commit()
    assert correr(v, monkeypatch, v.vencs[NOVIEMBRE]) == 0
    vencimiento_tarjeta_service.procesar_vencimientos_tarjetas(v.db)
    assert any("resumen" in n.mensaje for n in v.db.scalars(select(Notificacion)) if "DEBITO" not in (n.grupo_agrupacion or ""))


def test_tarjeta_archivada_con_deuda_sigue(v, monkeypatch):
    prender(v)
    v.comprar(OCTUBRE, "50000")
    tarjeta_service.archivar_tarjeta(v.db, v.uid, v.tarjeta.id)
    assert v.tarjeta.estado == EstadoTarjeta.ARCHIVADA
    assert correr(v, monkeypatch, v.vencs[OCTUBRE]) == 1
    assert v.deuda() == 0


# ---------------------------------------------------------------- La parte en dólares

@pytest.fixture
def m(db, e, monkeypatch):  # noqa: F811
    vida = Mixta(db, e)
    fijar_hoy(monkeypatch, vida.vencs[OCTUBRE] - timedelta(days=20))
    vida.dolar(vida.vencs[OCTUBRE], "1000")
    return vida


def test_dolares_con_pesos_queda_estimado(m, monkeypatch):
    prender(m, debito_automatico_billetera_id=m.pesos.id)
    compra = m.comprar(OCTUBRE, "20")
    assert correr(m, monkeypatch, m.vencs[OCTUBRE]) == 1
    assert (m.cuentan(compra), m.salieron_pesos(), m.salio()) == ([(D(26000), Moneda.ARS)], D(26000), 0)
    assert "$26.000" in avisos(m)[0] and "(estimado)" in avisos(m)[0]


def test_dolares_desde_la_cuenta_en_dolares(m, monkeypatch):
    prender(m, debito_automatico_billetera_id=m.pesos.id, debito_automatico_dolares="dolares")
    compra = m.comprar(OCTUBRE, "20")
    assert correr(m, monkeypatch, m.vencs[OCTUBRE]) == 1
    assert (m.cuentan(compra), m.salieron_pesos(), m.salio()) == ([(D(20), Moneda.USD)], 0, D(20))


def test_no_anotar_los_dolares(m, monkeypatch):
    prender(m, debito_automatico_billetera_id=m.pesos.id, debito_automatico_dolares="no")
    m.comprar(OCTUBRE, "20")
    assert correr(m, monkeypatch, m.vencs[OCTUBRE]) == 0
    assert m.deuda() == 20


# ---------------------------------------------------------------- Lo que se puede elegir

def test_elegir_mal_la_cuenta(v, e):  # noqa: F811
    for cambios, texto in (
        ({"debito_automatico_billetera_id": e["usd"].id}, "Elegí de qué cuenta en pesos se paga la tarjeta."),
        ({"debito_automatico_billetera_id": uuid4()}, "Elegí de qué cuenta en pesos se paga la tarjeta."),
        ({"debito_automatico_dolares": "dolares"}, "Elegí de qué cuenta en dólares se paga la tarjeta."),
        ({"debito_automatico_dolares": "dolares", "debito_automatico_billetera_usd_id": v.cuenta.id},
         "Elegí de qué cuenta en dólares se paga la tarjeta."),
    ):
        with pytest.raises(HTTPException) as error:
            prender(v, **cambios)
        assert (error.value.status_code, error.value.detail) == (400, texto)
        v.db.rollback()
        v.db.refresh(v.tarjeta)
        assert v.tarjeta.debito_automatico is False


def test_editar_otra_cosa_de_la_tarjeta_no_lo_cambia(v):
    prender(v, debito_automatico_monto="minimo")
    tarjeta_service.actualizar_tarjeta(v.db, v.uid, v.tarjeta.id, TarjetaCreditoUpdate(nombre="La negra"))
    v.db.refresh(v.tarjeta)
    assert (v.tarjeta.debito_automatico, v.tarjeta.debito_automatico_monto) == (True, "minimo")


def test_apagarlo_deja_de_anotar(v, monkeypatch):
    prender(v)
    v.comprar(OCTUBRE, "50000")
    v.comprar(NOVIEMBRE, "7000")
    correr(v, monkeypatch, v.vencs[OCTUBRE])
    prender(v, debito_automatico=False)
    assert correr(v, monkeypatch, v.vencs[NOVIEMBRE]) == 0
    assert v.deuda() == 7000


def test_rutas(v, e):
    """La pantalla lo prende, lo cambia y lo apaga; lo que no manda queda como estaba."""
    app.dependency_overrides[get_db] = lambda: v.db
    app.dependency_overrides[get_current_user] = lambda: e["usuario"]
    try:
        web, ruta = TestClient(app), f"/tarjetas/{v.tarjeta.id}"

        def ver(respuesta):
            assert respuesta.status_code == 200, respuesta.text
            return {k: x for k, x in respuesta.json().items() if k.startswith("debito_automatico")}

        apagado = {"debito_automatico": False, "debito_automatico_monto": "total", "debito_automatico_billetera_id": None,
                   "debito_automatico_dolares": "pesos", "debito_automatico_billetera_usd_id": None}
        assert ver(web.put(ruta, json={"nombre": "Visa"})) == apagado
        prendido = {**apagado, "debito_automatico": True, "debito_automatico_monto": "minimo",
                    "debito_automatico_billetera_id": str(v.cuenta.id), "debito_automatico_dolares": "no"}
        assert ver(web.put(ruta, json=prendido)) == prendido
        assert ver(web.put(ruta, json={"nombre": "La negra"})) == prendido
        assert web.put(ruta, json={"debito_automatico_monto": "la mitad"}).status_code == 422
        mala = web.put(ruta, json={"debito_automatico_billetera_id": str(uuid4())})
        assert (mala.status_code, mala.json()["error"]["message"]) == (400, "Elegí de qué cuenta en pesos se paga la tarjeta.")
        assert ver(web.put(ruta, json={"debito_automatico": False})) == {**prendido, "debito_automatico": False}
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("montos, cuentas, minimo, estimado, texto", [
    ({"ARS": D(50000)}, ["Galicia"], False, False,
     "Se anotó el pago de tu Visa: $50.000.\nSalió de Galicia. Si no fue así, borralo."),
    ({"ARS": D(76000)}, ["Galicia"], False, True,
     "Se anotó el pago de tu Visa: $76.000 (estimado).\nSalió de Galicia. Si te cobraron otro monto, corregilo."),
    ({"ARS": D(5000)}, ["Galicia"], True, False,
     "Se anotó el pago mínimo de tu Visa: $5.000 (estimado).\nSalió de Galicia. Si te cobraron otro monto, corregilo."),
    ({"ARS": D(50000), "USD": D(20)}, ["Galicia", "Galicia dólares"], False, False,
     "Se anotó el pago de tu Visa: $50.000 y US$20.\nSalió de Galicia y Galicia dólares. Si no fue así, borralo."),
])
def test_texto_del_aviso(montos, cuentas, minimo, estimado, texto):
    assert texto_debito_automatico("Visa", montos, cuentas, minimo=minimo, estimado=estimado) == texto
