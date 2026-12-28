# -*- coding: utf-8 -*-
"""
tests/test_sueldo_que_ya_entro.py — El sueldo que ya entró, pero no quedó cargado como sueldo.

Mucha gente corrige el saldo en vez de cargar el sueldo, o el sueldo queda sin subcategoría, como un
bono o en Cobros de personas. Esa plata ya está en la cuenta: no se puede esperar otra vez. Y al revés:
una plata cualquiera no tapa un sueldo que de verdad falta.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from app.models.categoria import Categoria
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion, MetodoPago, OrigenTransaccion, TipoTransaccion,
)
from app.models.usuario import Moneda
from app.schemas.transaccion import TransaccionCreate
from app.services.ajuste_saldo_service import registrar_control
from app.services.cobros_esperados_service import CobroEsperado, sin_los_que_ya_entraron
from app.services.permitirse_service import calcular_puede_permitirse
from app.services.transaccion_service import crear_transaccion
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import MILLON, Persona, dias, historia
from tests.test_v7_personas_cuentas import _compat, _cuenta, _gasto, db  # noqa: F401

CERO = D("0")
DIA_5 = date(2026, 12, 5)
FIN = date(2026, 12, 31)


def _entra(p, f, monto, cat, sub):
    """Un ingreso por el servicio de la app: mueve el saldo."""
    c = p.db.query(Categoria).filter(Categoria.nombre == cat, Categoria.tipo == "ingreso").one()
    s = p.db.query(Subcategoria).filter(
        Subcategoria.categoria_id == c.id, Subcategoria.nombre == sub
    ).one() if sub else None
    crear_transaccion(p.db, p.u.id, TransaccionCreate(
        tipo=TipoTransaccion.INGRESO, monto=D(monto), moneda=Moneda.ARS, fecha=f, descripcion=sub or cat,
        categoria_id=c.id, subcategoria_id=s.id if s else None, metodo_pago=MetodoPago.TRANSFERENCIA,
        billetera_id=p.cuenta.id, origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    ))


def _con_saldo(db, monkeypatch, monto, cobros, hoy=date(2026, 12, 4), **kw):  # noqa: F811
    p = Persona(db).cobra(*cobros, **kw)
    fijar_hoy(monkeypatch, hoy)
    registrar_control(db, p.u.id, p.cuenta.id, D(monto))
    return p


def _total(p, hoy):
    r = p.fin_de_mes(hoy)
    return r.libre_ars + r.ingreso_esperado


# ------------------------------------------------------------------------------
# Ya entró: no se cuenta dos veces
# ------------------------------------------------------------------------------

OTRAS_FORMAS = [
    ("Trabajo", "Sueldo"), ("Trabajo", None), ("Trabajo", "Bonos y extras"), ("Trabajo", "Freelance y changas"),
    ("Otros", "Ayuda familiar"), ("Otros", "Cobros de personas"),
]


@pytest.mark.parametrize("cat, sub", OTRAS_FORMAS)
def test_sueldo_cargado_de_otra_forma(db, monkeypatch, cat, sub):  # noqa: F811
    """Tenía $200.000 y el 5 entró $1.000.000: hasta fin de mes son siempre $1.200.000."""
    p = Persona(db).cobra(*historia(5))
    base = _total(p, date(2026, 12, 4)) - MILLON
    fijar_hoy(monkeypatch, DIA_5)
    _entra(p, DIA_5, MILLON, cat, sub)
    for hoy in dias(DIA_5, FIN):
        r = p.fin_de_mes(hoy)
        assert (r.ingreso_esperado, r.libre_ars) == (CERO, base + MILLON), hoy
        assert r.cobro_atrasado is False


def test_solo_actualizo_el_saldo(db, monkeypatch):  # noqa: F811
    p = _con_saldo(db, monkeypatch, "200000", historia(5), hoy=date(2026, 11, 20))
    assert _total(p, date(2026, 12, 4)) == D("1200000")
    fijar_hoy(monkeypatch, date(2026, 12, 6))
    registrar_control(db, p.u.id, p.cuenta.id, D("1200000"))
    for hoy in dias(date(2026, 12, 6), FIN):
        assert _total(p, hoy) == D("1200000"), hoy


@pytest.mark.parametrize("gastado", ["350000", "400000", "600000"])
def test_gasto_una_parte_antes_de_corregir_el_saldo(db, monkeypatch, gastado):  # noqa: F811
    """Tenía $150.000, cobró $1.000.000 el 5, gastó sin cargar nada y el 8 corrige el saldo."""
    p = _con_saldo(db, monkeypatch, "150000", historia(5), hoy=date(2026, 11, 20))
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    saldo = D("1150000") - D(gastado)
    registrar_control(db, p.u.id, p.cuenta.id, saldo)
    for hoy in dias(date(2026, 12, 8), FIN):
        assert _total(p, hoy) == saldo, hoy


def test_corrige_el_saldo_tres_veces(db, monkeypatch):  # noqa: F811
    """El 5 cobra y sube $950.000; el 8 baja $200.000 y el 11 baja $250.000: el sueldo no vuelve a sumarse."""
    p = _con_saldo(db, monkeypatch, "150000", historia(5), hoy=date(2026, 11, 20))
    for d, saldo in ((5, "1100000"), (8, "900000"), (11, "650000")):
        hoy = date(2026, 12, d)
        fijar_hoy(monkeypatch, hoy)
        registrar_control(db, p.u.id, p.cuenta.id, D(saldo))
        for f in dias(hoy, date(2026, 12, d + 2)):
            assert _total(p, f) == D(saldo), f


def test_quincena_gasto_una_parte_antes_de_corregir(db, monkeypatch):  # noqa: F811
    """Quincena de $400.000: el 7 corrige de $100.000 a $300.000. La del 20 se sigue esperando."""
    cobros = [(date(2026, m, d), D("400000")) for m in range(6, 12) for d in (5, 20)]
    p = _con_saldo(db, monkeypatch, "100000", cobros, hoy=date(2026, 11, 28))
    fijar_hoy(monkeypatch, date(2026, 12, 7))
    registrar_control(db, p.u.id, p.cuenta.id, D("300000"))
    r = p.fin_de_mes(date(2026, 12, 7))
    assert (r.libre_ars, r.ingreso_esperado) == (D("300000"), D("400000"))


def test_actualizo_el_saldo_y_despues_lo_cargo(db, monkeypatch):  # noqa: F811
    p = _con_saldo(db, monkeypatch, "200000", historia(5), hoy=date(2026, 11, 20))
    fijar_hoy(monkeypatch, date(2026, 12, 6))
    registrar_control(db, p.u.id, p.cuenta.id, D("1200000"))
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    _entra(p, DIA_5, MILLON, "Trabajo", "Sueldo")
    for hoy in dias(date(2026, 12, 8), FIN):
        assert _total(p, hoy) == D("1200000"), hoy


def test_quincena_que_solo_actualiza_el_saldo(db, monkeypatch):  # noqa: F811
    cobros = [(date(2026, m, d), D("400000")) for m in range(6, 12) for d in (5, 20)]
    p = _con_saldo(db, monkeypatch, "100000", cobros)
    for hoy, saldo, falta in ((DIA_5, "500000", "400000"), (date(2026, 12, 20), "900000", "0")):
        fijar_hoy(monkeypatch, hoy)
        registrar_control(db, p.u.id, p.cuenta.id, D(saldo))
        r = p.fin_de_mes(hoy)
        assert (r.libre_ars, r.ingreso_esperado) == (D(saldo), D(falta)), hoy


def test_en_dos_veces_y_en_otra_categoria(db, monkeypatch):  # noqa: F811
    p = _con_saldo(db, monkeypatch, "200000", historia(5))
    for f in (DIA_5, date(2026, 12, 7)):
        fijar_hoy(monkeypatch, f)
        _entra(p, f, D("500000"), "Otros", "Cobros de personas")
    assert _total(p, date(2026, 12, 7)) == D("1200000")


def test_me_lo_puedo_permitir_no_suma_el_sueldo_dos_veces(db, monkeypatch):  # noqa: F811
    """Con $1.200.000 en total, una compra de $1.100.000 da lo mismo lo haya cargado como lo haya cargado."""
    p = Persona(db).cobra(*historia(5))
    for m in range(5, 12):
        for d in (4, 14, 24):
            _gasto(db, p.u, p.cuenta, D("100000"), date(2026, m, d))
    fijar_hoy(monkeypatch, date(2026, 12, 6))
    registrar_control(db, p.u.id, p.cuenta.id, D("1200000"))
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    r = p.fin_de_mes(date(2026, 12, 8))
    assert r.rango.rango_bajo < r.rango.rango_alto < D("1000000")
    res = calcular_puede_permitirse(p.u.id, 1100000, "contado", db=db, hoy=date(2026, 12, 8))
    assert res["resultado"] == "no_alcanza"


# ------------------------------------------------------------------------------
# De verdad falta: se sigue esperando
# ------------------------------------------------------------------------------

def test_otra_fuente_habitual_no_tapa_el_sueldo(db, monkeypatch):  # noqa: F811
    """Freelance de $900.000 todos los 6, como siempre; el sueldo del 5 está atrasado."""
    p = _con_saldo(db, monkeypatch, "0", historia(5))
    p.cobra(*historia(6, hasta_mes=12, monto=D("900000")), sub="Freelance y changas")
    assert p.esperado(date(2026, 12, 8)) == MILLON


@pytest.mark.parametrize("monto", ["50000", "300000", "600000"])
def test_una_plata_mas_chica_no_tapa_el_sueldo(db, monkeypatch, monto):  # noqa: F811
    p = _con_saldo(db, monkeypatch, "0", historia(5))
    _entra(p, date(2026, 12, 4), D(monto), "Otros", "Cobros de personas")
    assert p.esperado(date(2026, 12, 8)) == MILLON


def test_una_correccion_chica_no_tapa_el_sueldo(db, monkeypatch):  # noqa: F811
    p = _con_saldo(db, monkeypatch, "150000", historia(5), hoy=date(2026, 11, 20))
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    registrar_control(db, p.u.id, p.cuenta.id, D("450000"))
    assert p.esperado(date(2026, 12, 8)) == MILLON


def test_una_plata_de_otra_semana_no_tapa_el_sueldo(db, monkeypatch):  # noqa: F811
    p = _con_saldo(db, monkeypatch, "0", historia(20), hoy=date(2026, 12, 4))
    _entra(p, date(2026, 12, 4), MILLON, "Trabajo", "Bonos y extras")
    assert p.esperado(date(2026, 12, 22)) == MILLON


def test_lo_que_falta_para_adelante_no_cambia(db, monkeypatch):  # noqa: F811
    """El 4 le entró plata de otro lado; el sueldo del 5 todavía no llegó a su fecha."""
    p = _con_saldo(db, monkeypatch, "0", historia(5))
    _entra(p, date(2026, 12, 4), MILLON, "Trabajo", "Bonos y extras")
    assert p.esperado(date(2026, 12, 4)) == MILLON


def test_pase_entre_cuentas_no_tapa_el_sueldo(db, monkeypatch):  # noqa: F811
    """Lo pasó de una cuenta a la otra y corrigió el saldo de las dos."""
    p = _con_saldo(db, monkeypatch, "1000000", historia(5), hoy=date(2026, 11, 20))
    otra = _cuenta(db, p.u, "Mercado Pago", Moneda.ARS, D("0"), entidad="mercadopago")
    db.commit()
    fijar_hoy(monkeypatch, date(2026, 12, 6))
    registrar_control(db, p.u.id, p.cuenta.id, D("0"))
    registrar_control(db, p.u.id, otra.id, D("1000000"))
    assert p.esperado(date(2026, 12, 8)) == MILLON


def test_cada_peso_tapa_un_solo_cobro():
    hoy = date(2026, 12, 8)
    dos = [CobroEsperado(DIA_5, MILLON), CobroEsperado(date(2026, 12, 7), D("400000"))]

    def quedan(ingresos=(), ajustes=()):
        return sin_los_que_ya_entraron(dos, list(ingresos), list(ajustes), hoy)

    assert quedan([(DIA_5, MILLON)]) == dos[1:]
    assert quedan([(DIA_5, D("1400000"))]) == []
    assert quedan([(DIA_5, D("400000"))]) == dos[:1]
    assert quedan() == dos
    # Lo mismo con Actualizar saldo, aunque alcance con menos
    assert quedan(ajustes=[(DIA_5, MILLON)]) == dos[1:]
    assert quedan(ajustes=[(DIA_5, D("600000"))]) == dos[1:]
    assert quedan(ajustes=[(DIA_5, D("1400000"))]) == []
    # Un ajuste para arriba y otro para abajo se compensan
    assert quedan(ajustes=[(DIA_5, MILLON), (hoy, -MILLON)]) == dos
