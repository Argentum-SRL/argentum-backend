# -*- coding: utf-8 -*-
"""
8.21 (28/12/2026): prepagar respeta el presupuesto elegido, y al cambiar la categoría o el presupuesto
de una compra con cuotas pagas, lo que se devolvió junto con ellas queda donde quedaron ellas.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import EstadoVerificacionTransaccion, MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.routers.grupos_cuotas import mapear_grupo_resumen
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import cuotas_service, que_es_plata_service, reintegro_service, transaccion_service
from tests.reloj import fijar_hoy
from tests.test_tarjeta_un_pago_modulos import _sqlite_compat, comprar, db, e, entorno  # noqa: F401
from tests.test_tarjeta_un_pago_presupuestos import COMPRA, VENCE, crear, dos, editar, pagar, usado  # noqa: F401

ENERO = date(2027, 1, 11)


def _grupo(db, compra) -> GrupoCuotas:
    return db.execute(select(GrupoCuotas).where(GrupoCuotas.transaccion_padre_id == compra.id)).scalar_one()


def _reintegrar(db, e, compra, monto="5000", dia=COMPRA):
    reintegro_service.registrar_o_actualizar_reintegro(db, e["usuario"].id, compra.id, D(monto), True, dia)


def _sin_tarjeta(db, e, monto, cuotas, **kw):
    return transaccion_service.crear_transaccion(db, e["usuario"].id, TransaccionCreate(
        es_padre_cuotas=True, tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=Moneda.ARS, fecha=COMPRA, descripcion="Heladera",
        categoria_id=e["cat_alim"].id, billetera_id=e["billetera"].id, metodo_pago=MetodoPago.TRANSFERENCIA,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, monto_total=D(monto)), **kw))


# --- Prepagar --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("como,esperado", [("viaje", (0, 30000)), ("excluida", (0, 0)), ("sola", (30000, 0))])
@pytest.mark.parametrize("cuotas,tarjeta", [(1, True), (3, True), (3, False)])
def test_prepagar_respeta_el_presupuesto(db, e, dos, como, esperado, cuotas, tarjeta):
    super_, viaje = dos
    elegido = {"viaje": {"presupuesto_id": viaje.id}, "excluida": {"excluir_presupuestos": True}, "sola": {}}[como]
    compra = (
        comprar(db, e, COMPRA, "30000", cuotas=cuotas, **elegido) if tarjeta
        else _sin_tarjeta(db, e, "30000", cuotas, **elegido)
    )
    cuotas_service.prepagar_grupo(db, _grupo(db, compra).id, e["usuario"].id, e["billetera"].id)
    assert (usado(db, super_, COMPRA), usado(db, viaje, COMPRA)) == esperado


def test_prepagar_con_una_paga(db, e, dos, monkeypatch):
    super_, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", cuotas=3, presupuesto_id=viaje.id)
    fijar_hoy(monkeypatch, VENCE)
    pagar(db, e, VENCE)
    cuotas_service.prepagar_grupo(db, _grupo(db, compra).id, e["usuario"].id, e["billetera"].id)
    assert (usado(db, super_, VENCE), usado(db, viaje, VENCE)) == (0, D(30000))


# --- Cambiar categoría o presupuesto con una cuota paga -----------------------------------------------------
def _cambiar(db, e, compra, viaje, que):
    if que == "presupuesto desde cuotas":
        cuotas_service.actualizar_grupo(db, _grupo(db, compra), GrupoCuotasUpdate(presupuesto_id=viaje.id))
    elif que == "presupuesto":
        editar(db, e, compra, presupuesto_id=viaje.id, excluir_presupuestos=False)
    elif que == "categoria":
        editar(db, e, compra, categoria_id=e["salud"].id, subcategoria_id=None)
    else:
        cuotas_service.actualizar_grupo(db, _grupo(db, compra), GrupoCuotasUpdate(categoria_id=e["salud"].id))


@pytest.fixture
def salud_o_viaje(db, e, dos):
    """Súper, y el lugar nuevo según qué se cambia: el presupuesto Viaje o uno de la categoría Salud."""
    super_, viaje = dos
    return super_, viaje, crear(db, e, "Salud", [e["salud"]])


QUE = ["presupuesto", "presupuesto desde cuotas", "categoria", "categoria desde cuotas"]


@pytest.mark.parametrize("que", QUE)
def test_lo_que_ya_se_pago_queda_junto(db, e, salud_o_viaje, monkeypatch, que):
    """30.000 en 3 con 5.000 de reintegro y una paga: Súper sigue en 5.000 y el nuevo arranca en la próxima."""
    super_, viaje, salud = salud_o_viaje
    nuevo = viaje if que.startswith("presupuesto") else salud
    compra = comprar(db, e, COMPRA, "30000", cuotas=3)
    _reintegrar(db, e, compra)
    fijar_hoy(monkeypatch, VENCE)
    pagar(db, e, VENCE)
    assert usado(db, super_, VENCE) == D(5000)
    _cambiar(db, e, compra, viaje, que)
    assert (usado(db, super_, VENCE), usado(db, nuevo, VENCE)) == (D(5000), 0)
    fijar_hoy(monkeypatch, ENERO)
    assert (usado(db, super_, ENERO), usado(db, nuevo, ENERO)) == (0, D(10000))


@pytest.mark.parametrize("que", QUE)
def test_el_reintegro_que_falta_descontar_va_con_las_que_faltan(db, e, salud_o_viaje, monkeypatch, que):
    super_, viaje, salud = salud_o_viaje
    nuevo = viaje if que.startswith("presupuesto") else salud
    compra = comprar(db, e, COMPRA, "30000", cuotas=3)
    fijar_hoy(monkeypatch, VENCE)
    pagar(db, e, VENCE)
    _reintegrar(db, e, compra, dia=VENCE)
    _cambiar(db, e, compra, viaje, que)
    assert (usado(db, super_, VENCE), usado(db, nuevo, VENCE)) == (D(10000), 0)
    fijar_hoy(monkeypatch, ENERO)
    assert (usado(db, super_, ENERO), usado(db, nuevo, ENERO)) == (0, D(5000))


@pytest.mark.parametrize("que", QUE)
def test_la_parte_que_ya_devolvio_otro(db, e, salud_o_viaje, monkeypatch, que):
    super_, viaje, salud = salud_o_viaje
    compra = comprar(db, e, COMPRA, "30000", cuotas=3)
    fijar_hoy(monkeypatch, VENCE)
    pagar(db, e, VENCE)
    cobros = Categoria(id=uuid4(), nombre="Ingresos", tipo=TipoCategoria.INGRESO, estado=EstadoCategoria.ACTIVA)
    db.add(cobros)
    db.flush()
    entro = transaccion_service.crear_transaccion(db, e["usuario"].id, TransaccionCreate(
        tipo=TipoTransaccion.INGRESO, monto=D(8000), moneda=Moneda.ARS, fecha=VENCE, descripcion="Ana",
        metodo_pago=MetodoPago.TRANSFERENCIA, billetera_id=e["billetera"].id, categoria_id=cobros.id,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA))
    que_es_plata_service.responder(db, e["usuario"].id, entro.id, "parte_de_gasto", gasto_id=compra.id)
    antes = usado(db, super_, VENCE)
    _cambiar(db, e, compra, viaje, que)
    assert usado(db, super_, VENCE) == antes == D(2000)
    assert usado(db, viaje if que.startswith("presupuesto") else salud, VENCE) == 0


@pytest.mark.parametrize("que", QUE)
def test_en_un_pago_va_todo_junto_aunque_este_paga(db, e, salud_o_viaje, monkeypatch, que):
    super_, viaje, salud = salud_o_viaje
    compra = comprar(db, e, COMPRA, "30000")
    _reintegrar(db, e, compra)
    fijar_hoy(monkeypatch, VENCE)
    pagar(db, e, VENCE)
    _cambiar(db, e, compra, viaje, que)
    assert (usado(db, super_, VENCE), usado(db, viaje if que.startswith("presupuesto") else salud, VENCE)) == (0, D(25000))
    ligados = db.execute(select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)).scalars().all()
    assert {(t.categoria_id, t.presupuesto_id) for t in ligados} == {(compra.categoria_id, compra.presupuesto_id)}


# --- El presupuesto desde el detalle de la compra (web) --------------------------------------------------
@pytest.mark.parametrize("cuotas", [1, 3])
def test_el_presupuesto_se_cambia_desde_el_detalle(db, e, dos, monkeypatch, cuotas):
    super_, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", cuotas=cuotas)
    grupo, cuota = _grupo(db, compra), D(30000) / cuotas

    def cambiar(**datos):
        cuotas_service.actualizar_grupo(db, grupo, GrupoCuotasUpdate(**datos))
        ve = mapear_grupo_resumen(db, grupo)
        return ve["presupuesto_id"], ve["excluir_presupuestos"], usado(db, super_, VENCE), usado(db, viaje, VENCE)

    fijar_hoy(monkeypatch, VENCE)
    assert cambiar(descripcion="Hotel") == (None, False, cuota, 0)
    assert cambiar(presupuesto_id=viaje.id, excluir_presupuestos=False) == (viaje.id, False, 0, cuota)
    assert cambiar(descripcion="Hotel 2") == (viaje.id, False, 0, cuota)  # sin mandarlo no cambia
    assert cambiar(presupuesto_id=None, excluir_presupuestos=True) == (None, True, 0, 0)
    assert cambiar(presupuesto_id=None, excluir_presupuestos=False) == (None, False, cuota, 0)


def test_junto_con_la_fecha_el_monto_y_la_categoria(db, e, dos, monkeypatch):
    super_, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", cuotas=3)
    cuotas_service.actualizar_grupo(db, _grupo(db, compra), GrupoCuotasUpdate(
        presupuesto_id=viaje.id, fecha_referencia=date(2026, 11, 12), monto_total_nuevo=D("60000"),
        categoria_id=e["salud"].id))
    fijar_hoy(monkeypatch, VENCE)
    assert (usado(db, super_, VENCE), usado(db, viaje, VENCE)) == (0, D(20000))


def test_un_presupuesto_ajeno_no_se_puede(db, e, dos):
    compra = comprar(db, e, COMPRA, "30000")
    with pytest.raises(HTTPException) as error:
        cuotas_service.actualizar_grupo(db, _grupo(db, compra), GrupoCuotasUpdate(presupuesto_id=uuid4()))
    assert (error.value.status_code, error.value.detail) == (404, "No se encontró ese presupuesto.")
