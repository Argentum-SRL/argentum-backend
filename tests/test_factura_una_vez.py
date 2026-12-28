# -*- coding: utf-8 -*-
"""
tests/test_factura_una_vez.py — La factura de este mes se descuenta una sola vez en fin de mes.

Hoy es 14/12/2026, el ciclo va del 1/12 al 31/12 y faltan 17 días. La factura que vence en el ciclo ya
sale de la plata libre: lo que se pagó de esa misma factura en los meses anteriores no puede volver a
restar como gasto del día a día.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from app.models.categoria import Categoria
from app.models.factura import Factura
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion, MetodoPago, OrigenTransaccion, TipoTransaccion,
)
from app.models.usuario import Moneda
from app.schemas.transaccion import TransaccionCreate
from app.services.ajuste_saldo_service import registrar_control
from app.services.factura_service import es_el_mismo_gasto, marcar_pagada
from app.services.gasto_cotidiano_service import _es_de_la_factura
from app.services.permitirse_dolares import finales_de_quien_cobra_en_dolares
from app.services.transaccion_service import crear_transaccion
from tests.test_cobros_esperados import Persona, historia
from tests.test_v7_personas_cuentas import HOY, _compat, _gasto, db  # noqa: F401

SALDO = D("500000")
LUZ = ("Vivienda", "Luz")


def _ids(db, cat, sub):  # noqa: F811
    c = db.query(Categoria).filter(Categoria.nombre == cat, Categoria.tipo == "egreso").one()
    s = db.query(Subcategoria).filter(
        Subcategoria.categoria_id == c.id, Subcategoria.nombre == sub
    ).one() if sub else None
    return c.id, s.id if s else None


def _paga(p, f, monto, concepto=LUZ, descripcion="Edesur"):
    cat, sub = _ids(p.db, *concepto)
    return crear_transaccion(p.db, p.u.id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=Moneda.ARS, fecha=f, descripcion=descripcion,
        categoria_id=cat, subcategoria_id=sub, metodo_pago=MetodoPago.DEBITO, billetera_id=p.cuenta.id,
        origen=OrigenTransaccion.MANUAL, estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    ))


def _persona(db, luz="60000", super_=None):  # noqa: F811
    """Paga la luz todos los 22 y, si se pide, hace un súper de `super_` cada día 8. Hoy tiene $500.000."""
    p = Persona(db).cobra(*historia(1, hasta_mes=12))
    for m in range(5, 12):
        if D(luz):
            _paga(p, date(2026, m, 22), luz)
        if super_:
            _gasto(db, p.u, p.cuenta, D(super_), date(2026, m, 8))
    registrar_control(db, p.u.id, p.cuenta.id, SALDO)
    return p


def _factura(p, monto="60000", concepto=LUZ, vence=date(2026, 12, 22), descripcion="Luz", **kw):
    cat, sub = _ids(p.db, *concepto) if concepto else (None, None)
    f = Factura(
        usuario_id=p.u.id, descripcion=descripcion, monto=D(monto), moneda=Moneda.ARS, categoria_id=cat,
        subcategoria_id=sub, fecha_vencimiento=vence, origen="whatsapp_foto", **kw,
    )
    p.db.add(f)
    p.db.commit()
    return f


def _rango(p):
    r = p.fin_de_mes(HOY)
    assert r.estado == "completo"
    return r.rango_bajo, r.rango_alto


@pytest.mark.parametrize("concepto, descripcion", [
    (LUZ, "Luz"),                      # misma subcategoría
    (("Vivienda", None), "Factura"),   # sin subcategoría: misma categoría
    (None, "EDESUR S.A. 12/2026"),     # sin categoría y con otra forma de escribirla: no se reconoce
    (None, "Edesur"),                  # sin categoría: mismo nombre
])
def test_solo_gasta_en_la_luz(db, concepto, descripcion):  # noqa: F811
    """$500.000 menos la factura de $60.000 y ningún otro gasto: $440.000."""
    p = _persona(db)
    _factura(p, concepto=concepto, descripcion=descripcion)
    if descripcion.startswith("EDESUR S.A."):
        assert _rango(p)[1] < D("410000")  # ante la duda se resta, como antes
    else:
        assert _rango(p) == (D("440000"), D("440000"))


def test_el_resto_de_los_gastos_se_sigue_estimando(db):  # noqa: F811
    """Súper de $300.000 por mes: faltan 17 días, unos $165.000 a $170.000, más la luz una sola vez."""
    p = _persona(db, super_="300000")
    _factura(p)
    assert _rango(p) == (D("270000"), D("275000"))
    r = p.fin_de_mes(HOY)
    assert (r.rango.gasto_restante_bajo, r.rango.gasto_restante_alto) == (D("165000"), D("170000"))


def test_pagarla_no_cambia_el_fin_de_mes(db):  # noqa: F811
    p = _persona(db, super_="300000")
    f = _factura(p)
    antes = _rango(p)
    tx = _paga(p, HOY, "60000")
    db.refresh(f)
    if f.estado == "pendiente":
        marcar_pagada(db, f.id, p.u.id, transaccion_id=tx.id)
    assert p.fin_de_mes(HOY).libre_ars == D("440000")
    assert _rango(p) == antes


def test_sin_factura_cargada_queda_como_antes(db):  # noqa: F811
    """La luz de este mes todavía no llegó: sigue dentro del gasto estimado."""
    p = _persona(db)
    bajo, alto = _rango(p)
    assert (bajo, alto) == (D("466000"), D("467000"))


def test_factura_sin_subcategoria_no_se_confunde_con_otro_gasto(db):  # noqa: F811
    """
    Farmacia de $150.000 por mes en tres compras y la primera prepaga de $120.000, cargada solo como
    Salud: se resta entera.
    """
    p = _persona(db, luz="0")
    for m in range(5, 12):
        for d in (5, 15, 25):
            _paga(p, date(2026, m, d), "50000", ("Salud", "Farmacia"), "Farmacity")
    registrar_control(db, p.u.id, p.cuenta.id, SALDO)
    antes = _rango(p)
    _factura(p, monto="120000", concepto=("Salud", None), descripcion="Swiss Medical")
    assert _rango(p) == tuple(x - D("120000") for x in antes)


@pytest.mark.parametrize("luz, alquiler", [("60000", "400000"), ("90000", "200000")])
def test_luz_cargada_solo_como_vivienda_no_es_el_alquiler(db, luz, alquiler):  # noqa: F811
    """Con la luz de $60.000 cargada solo como Vivienda sale la luz de antes, no el alquiler."""
    p = _persona(db, luz="0")
    for m in range(5, 12):
        _paga(p, date(2026, m, 3), alquiler, ("Vivienda", "Alquiler"), "Alquiler")
    registrar_control(db, p.u.id, p.cuenta.id, SALDO)
    solo_alquiler = _rango(p)
    for m in range(5, 12):
        _paga(p, date(2026, m, 22), luz)
    registrar_control(db, p.u.id, p.cuenta.id, SALDO)
    _factura(p, monto=luz, concepto=("Vivienda", None), descripcion="Factura")
    assert _rango(p) == tuple(x - D(luz) for x in solo_alquiler)


@pytest.mark.parametrize("monto, es", [
    ("29999", False), ("30000", True), ("60000", True), ("120000", True), ("120001", False),
])
def test_monto_parecido_solo_si_coincide_por_la_categoria(db, monto, es):  # noqa: F811
    p = _persona(db, luz="0")
    vivienda, luz = _ids(db, *LUZ)
    sin_sub = _factura(p, concepto=("Vivienda", None), descripcion="Factura")
    con_sub = _factura(p)
    assert _es_de_la_factura(sin_sub, vivienda, luz, "Edesur", D(monto)) is es
    # Con la misma subcategoría, el mismo nombre o un gasto sin subcategoría, el monto no importa
    assert _es_de_la_factura(con_sub, vivienda, luz, "Edesur", D(monto)) is True
    assert _es_de_la_factura(con_sub, None, None, "Luz", D(monto)) is True
    assert _es_de_la_factura(sin_sub, vivienda, None, "Edesur", D(monto)) is True


def test_descartada_o_de_otro_mes_no_cambia_nada(db):  # noqa: F811
    p = _persona(db)
    antes = _rango(p)
    _factura(p, estado="descartada")
    _factura(p, vence=date(2027, 1, 22))
    assert _rango(p) == antes


def test_factura_que_nunca_pago_antes(db):  # noqa: F811
    """Primera factura de gas: se resta entera y el resto no baja."""
    p = _persona(db, luz="0", super_="300000")
    antes = _rango(p)
    _factura(p, monto="40000", concepto=("Vivienda", "Gas"), descripcion="Metrogas")
    assert _rango(p) == tuple(x - D("40000") for x in antes)


def test_nunca_saca_mas_que_la_factura_de_ahora(db):  # noqa: F811
    """Este mes la luz vino de $20.000 y antes pagaba $60.000: del gasto estimado salen solo $20.000."""
    p = _persona(db)
    _factura(p, monto="20000")
    # Quedan $40.000 por mes: 17 días son entre $21.935 y $22.667
    assert _rango(p) == (D("457000"), D("458000"))


def test_el_ritmo_no_cambia(db):  # noqa: F811
    p = _persona(db, super_="300000")
    ritmo = p.fin_de_mes(HOY).ritmo_diario_habitual
    _factura(p)
    assert p.fin_de_mes(HOY).ritmo_diario_habitual == ritmo


def test_quien_cobra_en_dolares_usa_la_misma_cuenta(db):  # noqa: F811
    p = _persona(db)
    _factura(p)
    r = p.fin_de_mes(HOY)
    assert set(finales_de_quien_cobra_en_dolares(db, p.u, r, HOY)) == {D("440000")}


def test_es_el_mismo_gasto_otros_no_alcanza(db):  # noqa: F811
    """Una factura en Otros sin subcategoría no se parece a cualquier gasto de Otros."""
    p = _persona(db)
    f = _factura(p, concepto=("Otros", None), descripcion="Consorcio")
    otros, regalos = _ids(db, "Otros", "Regalos")
    assert es_el_mismo_gasto(f, otros, regalos, "Cumpleaños") is False
    assert es_el_mismo_gasto(f, otros, None, "consorcio") is True
