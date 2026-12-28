# -*- coding: utf-8 -*-
"""
Correcciones de la revisión de la compra con tarjeta en un pago: ¿me lo puedo permitir? (fijos de un admin,
suscripciones y dólares), cancelar, importar compras iguales, "¿cuánto gasté hoy?" y cambiar la tarjeta.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.cotizacion_dolar import CotizacionDolar
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.historial_suscripcion import HistorialSuscripcion
from app.models.subcategoria import Subcategoria
from app.models.suscripcion import EstadoSuscripcion, FrecuenciaSuscripcion, Suscripcion
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import MetodoPago, OrigenTransaccion, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    calendario_tarjeta_service,
    cuotas_service,
    gastos_consulta_service,
    historial_service,
    pago_resumen_service,
    reintegro_service,
    transaccion_service,
)
from app.services.cobro_suscripcion_service import _cobrar_suscripcion
from app.services.definiciones_service import cargar_contexto, es_gasto_por_compra
from app.services.importacion import persistencia_service
from app.services.importacion.schemas import TransaccionCruda
from app.services.permitirse_service import recolectar
from tests.reloj import fijar_hoy
from tests.test_rev_un_pago_casos import _importar_web, _preguntar, sueldo
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    ANIO,
    PENDIENTE,
    _sqlite_compat,
    comprar,
    db,
    e,
    entorno,
    hijas,
    total,
)

HOY = date(2026, 12, 15)
LEJOS = date(2027, 12, 31)


# --- ¿Me lo puedo permitir?: igual con débito que con tarjeta en un pago ---------------------------

def _debito(db, e, dia, monto, desc, cat=None, sub=None):
    transaccion_service.crear_transaccion(db, e["usuario"].id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=Moneda.ARS, fecha=dia, descripcion=desc,
        categoria_id=(cat or e["cat_alim"]).id, subcategoria_id=sub.id if sub else None,
        metodo_pago=MetodoPago.DEBITO, billetera_id=e["billetera"].id))


def _dolar_a_mil(db):
    dia = date(2026, 4, 1)
    while dia <= HOY:
        db.add(CotizacionDolar(id=uuid4(), fecha=dia, tipo="oficial", compra=D(1000), venta=D(1100), promedio=D(1050)))
        dia += timedelta(days=1)


def _suscripcion(db, e, monto, tarjeta, desde, moneda=Moneda.ARS, frecuencia=FrecuenciaSuscripcion.MENSUAL,
                 en_pesos=False):
    usd = moneda == Moneda.USD and not en_pesos
    s = Suscripcion(
        id=uuid4(), usuario_id=e["usuario"].id, nombre="Servicio", proximo_cobro=desde, estado=EstadoSuscripcion.ACTIVA,
        frecuencia=frecuencia, categoria_id=e["otros"].id,
        billetera_id=None if tarjeta else (e["usd"] if usd else e["billetera"]).id,
        tarjeta_id=(e["visa_usd"] if usd else e["tarjeta"]).id if tarjeta else None)
    db.add(s)
    db.flush()
    db.add(HistorialSuscripcion(id=uuid4(), suscripcion_id=s.id, monto=D(monto), moneda=moneda, vigente_desde=date(2026, 1, 1)))
    db.flush()
    while s.proximo_cobro <= HOY:
        assert _cobrar_suscripcion(db, s, HOY)
    return s


def _margenes(db, e, meses=3):
    db.flush()
    for c in db.execute(select(Cuota)).scalars():
        c.pagada = c.fecha_vencimiento <= HOY
    db.commit()
    return recolectar(db, e["usuario"], hoy=HOY).margenes[:meses]


@pytest.mark.parametrize("tarjeta", [False, True])
def test_permitirse_fijos_de_un_admin(db, e, tarjeta):
    """Cobra 1.000.000; súper 300.000 y el seguro 100.000, que la app reconoce sola como fijo."""
    e["usuario"].is_admin = True
    e["usd"].saldo_inicial = e["usd"].saldo_actual = D(0)
    seguros = Subcategoria(id=uuid4(), categoria_id=e["otros"].id, nombre="Seguros")
    db.add(seguros)
    sueldo(db, e)
    # El seguro y cinco compras chicas por mes (la app reconoce fijos recién con 40 movimientos)
    del_mes = [("100000", "Seguro auto", seguros)] + [("60000", f"Compra {n}", None) for n in "ABCDE"]
    for mes in range(4, 13):
        if tarjeta:
            for monto, desc, sub in del_mes:
                comprar(db, e, date(2026, mes, 12), monto, desc=desc, cat=e["otros"], sub=sub)
        elif mes > 4:
            for monto, desc, sub in del_mes:
                _debito(db, e, date(2026, mes, 10), monto, desc, cat=e["otros"], sub=sub)
    assert _margenes(db, e) == [D("600000.00")] * 3
    assert recolectar(db, e["usuario"], hoy=HOY).fijos == D(100000)


@pytest.mark.parametrize("tarjeta", [False, True])
def test_permitirse_suscripcion_en_dolares(db, e, tarjeta):
    """8.17: U$S 10 al dólar oficial (1.100) son 11.000 menos todos los meses, con débito o con tarjeta."""
    sueldo(db, e)
    _dolar_a_mil(db)
    for mes in range(5, 13):
        _debito(db, e, date(2026, mes, 10), "300000", "Coto")
    _suscripcion(db, e, 10, tarjeta, date(2026, 4, 12) if tarjeta else date(2026, 5, 10), moneda=Moneda.USD)
    assert _margenes(db, e) == [D("689000.00")] * 3


@pytest.mark.parametrize("tarjeta,con_dolar_tarjeta,margen", [
    (False, False, "689500.00"), (False, True, "686000.00"),
    # Con tarjeta entra al resumen en dólares: vale el dólar oficial, como las cuotas en dólares
    (True, False, "689000.00"), (True, True, "689000.00")])
def test_permitirse_suscripcion_en_dolares_que_se_cobra_en_pesos(db, e, tarjeta, con_dolar_tarjeta, margen):
    """8.17: el mes que ya tiene la cuota y los que siguen descuentan lo mismo que se cobra."""
    sueldo(db, e)
    _dolar_a_mil(db)
    if con_dolar_tarjeta:
        db.add(CotizacionDolar(id=uuid4(), fecha=date(2026, 4, 1), tipo="tarjeta", compra=D(1400), venta=D(1400), promedio=D(1400)))
    for mes in range(5, 13):
        _debito(db, e, date(2026, mes, 10), "300000", "Coto")
    _suscripcion(db, e, 10, tarjeta, date(2026, 4, 12) if tarjeta else date(2026, 5, 10), moneda=Moneda.USD, en_pesos=True)
    assert _margenes(db, e) == [D(margen)] * 3


def test_permitirse_suscripciones_en_dolares_segun_frecuencia_y_estado(db, e):
    """Anual se reparte en el año, la pausada no cuenta y se suman las de pesos."""
    sueldo(db, e)
    _dolar_a_mil(db)
    for mes in range(5, 13):
        _debito(db, e, date(2026, mes, 10), "300000", "Coto")
    futura = date(2027, 6, 10)
    _suscripcion(db, e, 120, False, futura, moneda=Moneda.USD, frecuencia=FrecuenciaSuscripcion.ANUAL)
    _suscripcion(db, e, 50, False, futura, moneda=Moneda.USD).estado = EstadoSuscripcion.PAUSADA
    _suscripcion(db, e, 5000, False, futura)
    assert _margenes(db, e) == [D("684000.00")] * 3


@pytest.mark.parametrize(
    "antes,ahora,margen",
    [
        ((10, Moneda.USD), (15000, Moneda.ARS), "685000.00"),
        ((12000, Moneda.ARS), (10, Moneda.USD), ("689500.00", "689000.00")),  # con débito, con tarjeta
        ((10, Moneda.USD), (20, Moneda.USD), ("679000.00", "678000.00")),
        ((12000, Moneda.ARS), (15000, Moneda.ARS), "685000.00"),
    ],
)
@pytest.mark.parametrize("tarjeta", [False, True])
def test_permitirse_suscripcion_que_cambio_de_precio_o_de_moneda(db, e, antes, ahora, margen, tarjeta):
    """Vale un solo precio, el vigente, en su moneda: nunca se suman el de antes y el de ahora."""
    sueldo(db, e)
    _dolar_a_mil(db)
    for mes in range(5, 13):
        _debito(db, e, date(2026, mes, 10), "300000", "Coto")
    s = _suscripcion(db, e, antes[0], tarjeta, date(2027, 6, 10), moneda=antes[1], en_pesos=True)
    db.add(HistorialSuscripcion(id=uuid4(), suscripcion_id=s.id, monto=D(ahora[0]), moneda=ahora[1],
                                vigente_desde=date(2026, 12, 1)))
    assert _margenes(db, e) == [D(margen if isinstance(margen, str) else margen[tarjeta])] * 3


def test_permitirse_suscripcion_en_dolares_sin_cotizacion_lo_dice(db, e):
    """Sin el valor del dólar no se inventa ni se deja afuera."""
    from app.services.cotizacion_reciente import CotizacionNoDisponibleError

    e["usd"].saldo_inicial = e["usd"].saldo_actual = D(0)
    sueldo(db, e)
    _suscripcion(db, e, 10, False, date(2027, 1, 10), moneda=Moneda.USD)
    with pytest.raises(CotizacionNoDisponibleError):
        _margenes(db, e)


def test_permitirse_la_heladera_no_se_tapa_con_las_suscripciones(db, e):
    """Lo que pasa del gasto de siempre se descuenta entero aunque haya suscripciones con débito."""
    e["usd"].saldo_inicial = e["usd"].saldo_actual = D(0)
    sueldo(db, e)
    for mes in range(5, 13):
        _debito(db, e, date(2026, mes, 10), "300000", "Coto")
    _suscripcion(db, e, 100000, False, date(2026, 5, 10))
    comprar(db, e, date(2026, 12, 12), "500000", desc="Heladera")
    assert _margenes(db, e) == [D("400000.00"), D("600000.00"), D("600000.00")]


def test_permitirse_suscripcion_anual_se_descuenta_cuando_vence(db, e):
    """120.000 por año son 10.000 por mes; el mes que vence el cobro se descuentan los 120.000."""
    e["usd"].saldo_inicial = e["usd"].saldo_actual = D(0)
    sueldo(db, e)
    for mes in range(5, 13):
        _debito(db, e, date(2026, mes, 10), "300000", "Coto")
    _suscripcion(db, e, 120000, True, date(2026, 12, 12), frecuencia=FrecuenciaSuscripcion.ANUAL)
    assert _margenes(db, e) == [D("580000.00"), D("690000.00"), D("690000.00")]


# --- Cancelar -----------------------------------------------------------------------------------------

def _filas(db, e, hoy):
    r = historial_service.listar_movimientos(db, e["usuario"].id, hoy=hoy, limit=100)
    return list(r.items) + list(r.proximos)


@pytest.mark.parametrize("cuotas", [1, 3])
def test_cancelar_borra_la_compra_de_todos_lados(db, e, monkeypatch, cuotas):
    hoy = date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy)
    u = e["usuario"].id
    c = comprar(db, e, date(2026, 12, 5), "30000", cuotas=cuotas)
    reintegro_service.registrar_o_actualizar_reintegro(db, u, c.id, D(5000), True, hoy)
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, u)
    db.expire_all()
    assert _filas(db, e, hoy) == []
    assert total(db, e, *ANIO, hoy=LEJOS) == 0
    assert c.reintegro_esperado is None
    assert not es_gasto_por_compra(c, cargar_contexto(db, u, hoy=LEJOS))
    fijar_hoy(monkeypatch, LEJOS)
    assert gastos_consulta_service.calcular_gastos_periodo(db, u, *ANIO)["ars"]["cantidad"] == 0


def test_cancelar_con_una_cuota_paga_deja_lo_pagado_y_su_reintegro(db, e, monkeypatch):
    u, hoy = e["usuario"].id, date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy)
    c = comprar(db, e, date(2026, 12, 5), "30000", cuotas=3)
    pago_resumen_service.pagar_resumen_tarjeta(
        db, u, e["tarjeta"].id, fecha_pago=hoy, fecha_resumen=hijas(db, c)[0].fecha,
        billetera_id=e["billetera"].id, moneda=Moneda.ARS)
    reintegro_service.registrar_o_actualizar_reintegro(db, u, c.id, D(5000), True, hoy)
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, u)
    db.expire_all()
    assert total(db, e, *ANIO, hoy=LEJOS) == D(5000)
    assert all(m.monto != 0 for m in _filas(db, e, hoy))


def test_cancelar_devuelve_la_parte_de_otro_como_ingreso(db, e, monkeypatch):
    """Si alguien ya pagó su parte de la compra, esa plata entró: al cancelar queda como ingreso."""
    hoy = date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy)
    c = comprar(db, e, date(2026, 12, 5), "30000")
    parte = Transaccion(
        id=uuid4(), usuario_id=e["usuario"].id, tipo=TipoTransaccion.EGRESO, monto=D(-10000), moneda=Moneda.ARS, fecha=hoy,
        descripcion="Juan", categoria_id=e["cat_alim"].id, metodo_pago=MetodoPago.TRANSFERENCIA,
        billetera_id=e["billetera"].id, reintegro_de_id=c.id, tipo_espejo="parte", es_cuota_hija=False, es_padre_cuotas=False,
        origen=OrigenTransaccion.MANUAL)
    db.add(parte)
    db.commit()
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, e["usuario"].id)
    db.expire_all()
    assert (parte.tipo, parte.monto, parte.reintegro_de_id) == (TipoTransaccion.INGRESO, D(10000), None)
    assert total(db, e, *ANIO, hoy=LEJOS) == 0


# --- Importar compras iguales ---------------------------------------------------------------------------

@pytest.mark.parametrize("primera_vez", [[0], [1], [2], [0, 2], [1, 2], [0, 1, 2]])
def test_importar_tres_iguales_en_dos_veces(db, e, primera_vez):
    def resumen():
        return [TransaccionCruda(fecha=date(2026, 9, 9), descripcion="CAFE", monto=D(4000), moneda="ARS",
                                 categoria_id=e["otros"].id) for _ in range(3)]

    def guardadas():
        return len(db.execute(select(Transaccion).where(Transaccion.es_padre_cuotas.is_(True))).scalars().all())

    _, r = _importar_web(db, e, resumen(), [i in primera_vez for i in range(3)])
    assert r["importadas"] == len(primera_vez) == guardadas()
    dup, r = _importar_web(db, e, resumen())
    assert Counter(dup)[True] == len(primera_vez)
    assert r["importadas"] == 3 - len(primera_vez) and guardadas() == 3
    _, r = _importar_web(db, e, resumen(), [True] * 3)  # todo marcado a mano: ya están las tres
    assert (r["importadas"], r["duplicadas"]) == (0, 3) and guardadas() == 3


def test_importar_sin_resumen_guardado_usa_lo_pedido(db, e):
    cafe = TransaccionCruda(fecha=date(2026, 9, 9), descripcion="CAFE", monto=D(4000), moneda="ARS")
    libres = persistencia_service.codigos_libres(db, e["usuario"].id, e["tarjeta"].id, [cafe, cafe])
    assert [len(set(v)) for v in libres.values()] == [2]


# --- "¿Cuánto gasté hoy?" ---------------------------------------------------------------------------------

def test_wpp_textos_de_lo_que_cuenta_despues(db, e, monkeypatch):
    hoy = date(2026, 12, 5)
    fijar_hoy(monkeypatch, hoy)
    assert _preguntar(db, e, "cuánto gasté hoy?") == "Hoy no anotaste gastos."
    c = comprar(db, e, hoy, "30000")
    vence = hijas(db, c)[0].fecha.strftime("%d/%m")
    assert _preguntar(db, e, "cuánto gasté hoy?") == f"Hoy anotaste $30.000 con tarjeta.\nCuenta como gasto el {vence}."
    assert _preguntar(db, e, "cuánto gasté hoy en alimentación?") == (
        f"Hoy anotaste $30.000 en {e['cat_alim'].nombre} con tarjeta.\nCuenta como gasto el {vence}.")
    assert _preguntar(db, e, "cuánto gasté hoy en coto?") == (
        f"Hoy anotaste $30.000 de _coto_ con tarjeta.\nCuenta como gasto el {vence}.")
    assert "no anotaste gastos en Salud" in _preguntar(db, e, "cuánto gasté hoy en salud?")
    assert _preguntar(db, e, "cuánto gasté ayer?") == "Ayer no anotaste gastos."
    comprar(db, e, hoy, "9000", cuotas=3, desc="Zapatillas")
    comprar(db, e, hoy, "50", desc="Steam", usd=True)
    m = _preguntar(db, e, "cuánto gasté hoy?")
    assert m.startswith("Hoy anotaste $39.000 y ") and m.endswith("con tarjeta.\nCuenta como gasto cuando vence cada resumen.")


def test_wpp_si_hay_gastos_contesta_como_siempre(db, e, monkeypatch):
    hoy = date(2026, 12, 5)
    fijar_hoy(monkeypatch, hoy)
    comprar(db, e, hoy, "30000")
    _debito(db, e, hoy, "8000", "Kiosco")
    db.commit()
    assert _preguntar(db, e, "cuánto gasté hoy?") == "Hoy gastaste $8.000 en 1 gasto."


def test_wpp_sin_confirmar_o_cancelada_no_es_una_compra(db, e, monkeypatch):
    hoy = date(2026, 12, 5)
    fijar_hoy(monkeypatch, hoy)
    comprar(db, e, hoy, "30000", estado=PENDIENTE)
    c = comprar(db, e, hoy, "7000")
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, e["usuario"].id)
    assert _preguntar(db, e, "cuánto gasté hoy?") == "Hoy no anotaste gastos."


def test_wpp_ayer_ya_conto_en_otro_mes(db, e, monkeypatch):
    """Lo comprado el mes pasado que contó este mes: no dice que no anotaste nada."""
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    c = comprar(db, e, date(2026, 11, 5), "30000")
    m = _preguntar(db, e, "cuánto gasté el mes pasado?")
    assert "anotaste $30.000 con tarjeta" in m and hijas(db, c)[0].fecha.strftime("%d/%m") in m


# --- Cambiar la tarjeta sin tocar la fecha -------------------------------------------------------------------

@pytest.mark.parametrize("cuotas, pagadas", [(1, 0), (3, 0), (3, 1)])
def test_cambiar_la_tarjeta_no_cambia_el_dia_de_la_compra(db, e, monkeypatch, cuotas, pagadas):
    u, hoy = e["usuario"].id, date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy)
    c = comprar(db, e, date(2026, 11, 20), "30000", cuotas=cuotas)
    otra = TarjetaCredito(
        id=uuid4(), usuario_id=u, billetera_id=e["billetera"].id, nombre="Master", red=RedTarjeta.MASTERCARD, dia_cierre=3,
        dia_vencimiento=15, limite_credito=D(9000000), moneda=Moneda.ARS, estado=EstadoTarjeta.ACTIVA)
    db.add(otra)
    db.commit()
    if pagadas:
        pago_resumen_service.pagar_resumen_tarjeta(
            db, u, e["tarjeta"].id, fecha_pago=hoy, fecha_resumen=hijas(db, c)[0].fecha,
            billetera_id=e["billetera"].id, moneda=Moneda.ARS)
    cuotas_service.actualizar_grupo(db, db.get(GrupoCuotas, c.grupo_cuotas_id), GrupoCuotasUpdate(tarjeta_id=otra.id))
    db.expire_all()
    assert c.fecha == date(2026, 11, 20) and c.tarjeta_id == otra.id
    filas = hijas(db, c)
    assert len(filas) == cuotas and total(db, e, *ANIO, hoy=LEJOS) == D(30000)
    if pagadas:
        esperado = calendario_tarjeta_service.vencimiento_proximo(otra, hoy)
    else:
        esperado = calendario_tarjeta_service.resumen_de_compra(otra, c.fecha, proximo_resumen=False)[1]
    assert filas[pagadas].fecha == esperado
