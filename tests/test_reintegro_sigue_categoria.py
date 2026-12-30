# -*- coding: utf-8 -*-
"""
Al cambiar la categoría de una compra, su reintegro y la parte que devolvió otro la siguen: si no, el
presupuesto de la categoría vieja queda restando. La categoría que alguien le puso a mano no se pisa.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.transaccion import EstadoVerificacionTransaccion, MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.schemas.presupuesto import PresupuestoCategoriaInput
from app.schemas.transaccion import InfoCuotas, TransaccionCreate, TransaccionUpdate
from app.services import (
    cuotas_service,
    presupuesto_service,
    que_es_plata_service,
    reintegro_service,
    transaccion_service,
)
from tests.reloj import fijar_hoy
from tests.test_credito_1_cuota_resumen import (  # noqa: F401  (fixtures compartidas)
    _sqlite_compat,
    db,
    entorno,
)

HOY = date(2026, 12, 20)
COMPRA = date(2026, 11, 10)
ANIO = (date(2026, 1, 1), date(2027, 12, 31))


@pytest.fixture
def x(db, entorno, monkeypatch):  # noqa: F811
    fijar_hoy(monkeypatch, HOY)
    ropa = Categoria(id=uuid4(), nombre="Indumentaria", tipo=TipoCategoria.EGRESO, estado=EstadoCategoria.ACTIVA)
    salud = Categoria(id=uuid4(), nombre="Salud", tipo=TipoCategoria.EGRESO, estado=EstadoCategoria.ACTIVA)
    db.add_all([ropa, salud])
    db.flush()
    cobros = Categoria(id=uuid4(), nombre="Ingresos", tipo=TipoCategoria.INGRESO, estado=EstadoCategoria.ACTIVA)
    calzado = Subcategoria(id=uuid4(), categoria_id=ropa.id, nombre="Calzado")
    db.add_all([calzado, cobros])
    db.commit()
    return {**entorno, "ropa": ropa, "salud": salud, "calzado": calzado, "cobros": cobros}


def comprar(db, x, cuotas=1, tarjeta=True, monto="30000"):
    return transaccion_service.crear_transaccion(db, x["usuario"].id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=Moneda.ARS, fecha=COMPRA, descripcion="Coto",
        categoria_id=x["cat_alim"].id, subcategoria_id=x["sub_super"].id, billetera_id=x["billetera"].id,
        metodo_pago=MetodoPago.CREDITO if tarjeta else MetodoPago.DEBITO,
        tarjeta_id=x["tarjeta"].id if tarjeta else None,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, monto_total=D(monto)) if tarjeta else None))


def reintegrar(db, x, compra, monto="5000"):
    reintegro_service.registrar_o_actualizar_reintegro(
        db=db, usuario_id=x["usuario"].id, transaccion_id=compra.id, monto=D(monto), recibido=True,
        fecha_recibido=date(2026, 11, 12))


def cuotas_de(db, compra):
    return db.execute(select(Transaccion).join(Cuota, Cuota.transaccion_id == Transaccion.id)
                      .where(Cuota.grupo_id == compra.grupo_cuotas_id).order_by(Cuota.numero_cuota)).scalars().all()


def espejos(db, compra):
    db.flush()
    db.expire_all()
    return db.execute(select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)).scalars().all()


def usado(db, x, cat):
    return presupuesto_service.calcular_gasto_en_periodo(
        db, x["usuario"].id, [PresupuestoCategoriaInput(categoria_id=cat.id)], *ANIO, Moneda.ARS, hoy=ANIO[1])


def editar(db, x, tx, **datos):
    transaccion_service.actualizar_transaccion(db, x["usuario"].id, tx.id, TransaccionUpdate(**datos))


def cambiar(db, x, compra, desde, cat, sub=None):
    """Cambia la categoría desde cada lugar donde se puede: la compra, su cuota o la pantalla de cuotas."""
    if desde == "grupo":
        cuotas_service.actualizar_grupo(db, db.get(GrupoCuotas, compra.grupo_cuotas_id), GrupoCuotasUpdate(
            categoria_id=cat.id, subcategoria_id=sub.id if sub else None))
        return
    tx = compra if desde == "compra" else cuotas_de(db, compra)[0]
    editar(db, x, tx, categoria_id=cat.id, subcategoria_id=sub.id if sub else None)


FORMAS = [
    pytest.param(dict(tarjeta=False), "compra", id="debito"),
    pytest.param(dict(cuotas=1), "compra", id="un pago, desde la compra"),
    pytest.param(dict(cuotas=1), "cuota", id="un pago, desde su cuota"),
    pytest.param(dict(cuotas=1), "grupo", id="un pago, desde cuotas"),
    pytest.param(dict(cuotas=3), "compra", id="3 cuotas, desde la compra"),
    pytest.param(dict(cuotas=3), "grupo", id="3 cuotas, desde cuotas"),
]


@pytest.mark.parametrize("como, desde", FORMAS)
def test_el_reintegro_sigue_a_la_compra(db, x, como, desde):
    compra = comprar(db, x, **como)
    reintegrar(db, x, compra)
    saldo = x["billetera"].saldo_actual
    assert (usado(db, x, x["cat_alim"]), usado(db, x, x["ropa"])) == (D(25000), 0)
    cambiar(db, x, compra, desde, x["ropa"], x["calzado"])
    assert {(t.categoria_id, t.subcategoria_id) for t in espejos(db, compra)} == {(x["ropa"].id, x["calzado"].id)}
    assert (usado(db, x, x["cat_alim"]), usado(db, x, x["ropa"])) == (0, D(25000))
    # Y otra vez, ahora sin subcategoría
    cambiar(db, x, compra, desde, x["salud"])
    assert {(t.categoria_id, t.subcategoria_id) for t in espejos(db, compra)} == {(x["salud"].id, None)}
    assert (usado(db, x, x["ropa"]), usado(db, x, x["salud"])) == (0, D(25000))
    assert x["billetera"].saldo_actual == saldo


@pytest.mark.parametrize("como, desde", FORMAS)
def test_no_pisa_la_categoria_puesta_a_mano(db, x, como, desde):
    compra = comprar(db, x, **como)
    reintegrar(db, x, compra)
    # Con tarjeta el reintegro son dos filas (padre y cuota); se cambia la que se ve
    a_mano = [t for t in espejos(db, compra) if not t.es_padre_cuotas][0]
    editar(db, x, a_mano, categoria_id=x["salud"].id, subcategoria_id=None)
    cambiar(db, x, compra, desde, x["ropa"], x["calzado"])
    espejos(db, compra)
    assert (a_mano.categoria_id, a_mano.subcategoria_id) == (x["salud"].id, None)
    assert (usado(db, x, x["cat_alim"]), usado(db, x, x["ropa"]), usado(db, x, x["salud"])) == (
        0, D(30000), D(-5000))


def test_solo_la_subcategoria(db, x):
    otra = Subcategoria(id=uuid4(), categoria_id=x["cat_alim"].id, nombre="Verdulería")
    db.add(otra)
    db.flush()
    compra = comprar(db, x)
    reintegrar(db, x, compra)
    editar(db, x, compra, subcategoria_id=otra.id)
    assert {(t.categoria_id, t.subcategoria_id) for t in espejos(db, compra)} == {(x["cat_alim"].id, otra.id)}


def test_cambiar_el_nombre_no_mueve_nada(db, x):
    compra = comprar(db, x)
    reintegrar(db, x, compra)
    editar(db, x, compra, descripcion="Jumbo")
    assert {t.categoria_id for t in espejos(db, compra)} == {x["cat_alim"].id}


def test_una_sola_cuota_no_mueve_el_reintegro_de_la_compra(db, x):
    """El reintegro es de la compra entera: cambiar una cuota suelta cambia solo esa."""
    compra = comprar(db, x, cuotas=3)
    reintegrar(db, x, compra)
    cambiar(db, x, compra, "cuota", x["ropa"])
    assert compra.categoria_id == x["cat_alim"].id
    assert {t.categoria_id for t in espejos(db, compra)} == {x["cat_alim"].id}


@pytest.mark.parametrize("como, desde", FORMAS)
def test_la_parte_que_devolvio_otro_tambien(db, x, como, desde):
    compra = comprar(db, x, **como)
    entro = transaccion_service.crear_transaccion(db, x["usuario"].id, TransaccionCreate(
        tipo=TipoTransaccion.INGRESO, monto=D(8000), moneda=Moneda.ARS, fecha=date(2026, 11, 15), descripcion="Ana",
        categoria_id=x["cobros"].id,
        metodo_pago=MetodoPago.TRANSFERENCIA, billetera_id=x["billetera"].id,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA))
    que_es_plata_service.responder(db, x["usuario"].id, entro.id, "parte_de_gasto", gasto_id=compra.id)
    cambiar(db, x, compra, desde, x["ropa"])
    assert {t.categoria_id for t in espejos(db, compra)} == {x["ropa"].id}
    assert (usado(db, x, x["cat_alim"]), usado(db, x, x["ropa"])) == (0, D(22000))
