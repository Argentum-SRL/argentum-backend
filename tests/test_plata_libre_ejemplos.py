# -*- coding: utf-8 -*-
"""
tests/test_plata_libre_ejemplos.py — Muchas personas distintas y un solo número.

Cada persona tiene $500.000 en el banco el 14/12/2026 y su ciclo va del 1/12 al 31/12. Lo que
vence y lo que falta cobrar está escrito a mano al lado de cada una. La plata libre tiene que dar
eso mismo en la web, en WhatsApp y en ¿Me lo puedo permitir?.

Abajo: los gastos viejos a precios de hoy (8.15 a) y los pagos pendientes de la tarjeta de fin de mes.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D
import uuid

import pytest

from app.models.tarjeta_credito import TarjetaCredito
from app.models.tools import IPCCache
from app.models.usuario import Moneda
from app.routers.dashboard import get_fin_de_mes, get_resumen_completo
from app.routers.whatsapp.enriquecedores import enriquecer_respuesta_por_intent
from app.services.fin_de_mes_textos import textos_tarjeta
from app.services.gasto_cotidiano_service import gasto_cotidiano
from app.services.pago_resumen_service import pagar_resumen_tarjeta
from app.services.permitirse_dolares import finales_de_quien_cobra_en_dolares
from app.services.permitirse_service import calcular_puede_permitirse
from app.services.transaccion_service import crear_transaccion
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.utils.formato import formatear_monto
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import MILLON, Persona, historia
from tests.test_plata_libre_vida_real import _compra, _suscripcion, _tarjeta
from tests.test_v7_personas_cuentas import HOY, _compat, _cuenta, _gasto, db  # noqa: F401

VENCE = date(2026, 12, 20)
CERO = D("0")


def _nueva(db, dolares=None):  # noqa: F811
    p = Persona(db)
    p.banco = _cuenta(db, p.u, "Banco", Moneda.ARS, D("500000"))
    p.usd = _cuenta(db, p.u, "Dólares", Moneda.USD, D(dolares)) if dolares else None
    db.commit()
    return p


def _en_cuotas(p, t, total, cuotas, f):
    from app.models.categoria import Categoria
    from app.models.transaccion import (
        EstadoVerificacionTransaccion, MetodoPago, OrigenTransaccion, TipoTransaccion,
    )

    cat = p.db.query(Categoria).filter(Categoria.nombre == "Alimentación").one()
    crear_transaccion(p.db, p.u.id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(total), moneda=Moneda.ARS, fecha=f, descripcion="Heladera",
        categoria_id=cat.id, metodo_pago=MetodoPago.CREDITO, billetera_id=t.billetera_id, tarjeta_id=t.id,
        es_padre_cuotas=True, origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, cuota_inicial=1, monto_total=D(total)),
    ))


# ------------------------------------------------------------------------------
# Personas: cada una devuelve (persona, libre en pesos, libre en dólares, lo que falta cobrar)
# ------------------------------------------------------------------------------

def sueldo_fijo_sin_deudas(db):  # noqa: F811
    return _nueva(db).cobra(*historia(10, hasta_mes=12)), "500000", "0", CERO


def sueldo_fijo_que_falta_cobrar(db):  # noqa: F811
    return _nueva(db).cobra(*historia(20)), "500000", "0", MILLON


def sueldo_atrasado(db):  # noqa: F811
    return _nueva(db).cobra(*historia(10)), "500000", "0", MILLON


def sueldo_adelantado(db):  # noqa: F811
    p = _nueva(db).cobra(*historia(20), (date(2026, 12, 14), MILLON))
    return p, "500000", "0", CERO


def quincena(db):  # noqa: F811
    cobros = [(date(2026, m, d), D("400000")) for m in range(7, 13) for d in (5, 20) if (m, d) != (12, 20)]
    return _nueva(db).cobra(*cobros), "500000", "0", D("400000")


def dos_trabajos(db):  # noqa: F811
    """$300.000 el 5, ya cobrado, y $400.000 el 20."""
    p = _nueva(db).cobra(*historia(5, hasta_mes=12, monto=D("300000")))
    p.cobra(*historia(20, monto=D("400000")), sub="Freelance y changas")
    return p, "500000", "0", D("400000")


def changas(db):  # noqa: F811
    cobros = [(date(2026, m, d), D(x)) for m, d, x in (
        (8, 3, 40000), (8, 9, 90000), (8, 25, 30000), (9, 1, 60000), (9, 17, 45000), (9, 30, 120000),
        (10, 12, 35000), (10, 14, 70000), (10, 29, 50000), (11, 6, 80000), (11, 23, 65000), (12, 3, 30000),
    )]
    return _nueva(db).cobra(*cobros, sub="Freelance y changas"), "500000", "0", CERO


def sin_ingresos(db):  # noqa: F811
    p = _nueva(db)
    _gasto(db, p.u, p.banco, D("20000"), date(2026, 12, 2))
    return p, "480000", "0", CERO


def con_cuotas_en_la_tarjeta(db):  # noqa: F811
    """$90.000 en 3 cuotas: este ciclo vence una. $50.000 en un pago después del cierre: vence en enero."""
    p = _nueva(db).cobra(*historia(10, hasta_mes=12))
    t = _tarjeta(db, p.u, p.banco)
    _en_cuotas(p, t, "90000", 3, date(2026, 11, 20))
    _compra(db, p.u, t, "50000", Moneda.ARS, date(2026, 12, 10))
    return p, "470000", "0", CERO


def pago_en_parte(db):  # noqa: F811
    """Debía $100.000 y pagó $40.000: salieron 40.000 y quedan 60.000."""
    p = _nueva(db).cobra(*historia(10, hasta_mes=12))
    t = _tarjeta(db, p.u, p.banco)
    _compra(db, p.u, t, "100000", Moneda.ARS, date(2026, 11, 20))
    pagar_resumen_tarjeta(db, p.u.id, t.id, fecha_pago=HOY, fecha_resumen=VENCE, moneda=Moneda.ARS,
                          monto=D("40000"))
    return p, "400000", "0", CERO


def pago_en_parte_y_compra_olvidada(db):  # noqa: F811
    """Lo mismo, y después carga una compra de $30.000 de ese resumen."""
    p, *_ = pago_en_parte(db)
    t = db.query(TarjetaCredito).filter(TarjetaCredito.usuario_id == p.u.id).one()
    _compra(db, p.u, t, "30000", Moneda.ARS, date(2026, 11, 22))
    return p, "370000", "0", CERO


def resumen_en_dos_monedas_pagado_en_parte(db):  # noqa: F811
    """$100.000 y US$100. Pagó US$40 y $70.000: faltan $30.000 y US$60."""
    p = _nueva(db, dolares="300").cobra(*historia(10, hasta_mes=12))
    t = _tarjeta(db, p.u, p.banco)
    _compra(db, p.u, t, "100000", Moneda.ARS, date(2026, 11, 20))
    _compra(db, p.u, t, "100", Moneda.USD, date(2026, 11, 21))
    pagar_resumen_tarjeta(db, p.u.id, t.id, fecha_pago=HOY, fecha_resumen=VENCE, moneda=Moneda.USD,
                          monto=D("40"), billetera_id=p.usd.id)
    pagar_resumen_tarjeta(db, p.u.id, t.id, fecha_pago=HOY, fecha_resumen=VENCE, moneda=Moneda.ARS,
                          monto=D("70000"))
    return p, "400000", "200", CERO


def suscripcion_en_la_tarjeta(db):  # noqa: F811
    """Netflix de $15.000 el 18/12 entra en el resumen de enero: este ciclo no sale nada."""
    p = _nueva(db).cobra(*historia(10, hasta_mes=12))
    _suscripcion(db, p.u, "15000", Moneda.ARS, date(2026, 12, 18), tarjeta=_tarjeta(db, p.u, p.banco))
    return p, "500000", "0", CERO


def suscripcion_en_la_cuenta(db):  # noqa: F811
    p = _nueva(db).cobra(*historia(10, hasta_mes=12))
    _suscripcion(db, p.u, "15000", Moneda.ARS, date(2026, 12, 18), cuenta=p.banco)
    return p, "485000", "0", CERO


def con_dolares_guardados(db):  # noqa: F811
    return _nueva(db, dolares="1000").cobra(*historia(10, hasta_mes=12)), "500000", "1000", CERO


PERSONAS = [
    sueldo_fijo_sin_deudas, sueldo_fijo_que_falta_cobrar, sueldo_atrasado, sueldo_adelantado, quincena,
    dos_trabajos, changas, sin_ingresos, con_cuotas_en_la_tarjeta, pago_en_parte,
    pago_en_parte_y_compra_olvidada, resumen_en_dos_monedas_pagado_en_parte, suscripcion_en_la_tarjeta,
    suscripcion_en_la_cuenta, con_dolares_guardados,
]


def _whatsapp(db, p, intent, texto):  # noqa: F811
    ia = {}
    enriquecer_respuesta_por_intent(
        intent_detectado=intent, resultado_ia=ia, mensaje_texto=texto, usuario=p.u, db=db,
    )
    return ia["respuesta_usuario"]


@pytest.mark.parametrize("persona", PERSONAS, ids=lambda f: f.__name__)
def test_el_mismo_numero_en_todos_lados(db, persona):  # noqa: F811
    p, pesos, dolares, falta_cobrar = persona(db)
    pesos, dolares = D(pesos), D(dolares)

    tarjeta = get_fin_de_mes(db=db, current_user=p.u)
    assert (tarjeta["libre_ars"], tarjeta["libre_usd"]) == (pesos, dolares)
    assert tarjeta["ingreso_esperado"] == falta_cobrar

    inicio = get_resumen_completo(db=db, current_user=p.u)["saldo_disponible"]
    assert D(str(inicio["ars"]["saldo_disponible"])) == pesos
    assert D(str(inicio["usd"]["saldo_disponible"])) == dolares

    saldo = _whatsapp(db, p, "consultar_saldo", "¿cuánta plata tengo?")
    assert f"Libres: {formatear_monto(pesos, 'ARS', con_decimales=False)}," in saldo
    if dolares:
        assert f"(libres {formatear_monto(dolares, 'USD', con_decimales=False)})" in saldo

    permitirse = calcular_puede_permitirse(p.u.id, 1000, "contado", db=db, hoy=HOY)
    assert D(str(permitirse["libre"])) == pesos


# ------------------------------------------------------------------------------
# Los gastos viejos, a precios de hoy (8.15 a)
# ------------------------------------------------------------------------------

MESES = [(2025, 11), (2025, 12), *((2026, m) for m in range(1, 13))]


def _gasta_lo_mismo(db, suba, cobro_dia=10):  # noqa: F811
    """
    Compra siempre lo mismo, $600.000 por mes a precios de noviembre de 2026, y los precios suben
    `suba` por mes. La inflación está cargada hasta noviembre.
    """
    p = _nueva(db)
    p.cobra(*((date(y, m, cobro_dia), MILLON) for y, m in MESES))
    for i, (y, m) in enumerate(MESES[:-1]):
        nivel = (1 + D(suba)) ** (i - 12)
        for d in (3, 13, 23):
            _gasto(db, p.u, p.banco, (D("200000") * nivel).quantize(D("0.01")), date(y, m, d))
        if D(suba):
            db.add(IPCCache(id=uuid.uuid4(), fecha_dato=f"{y}-{m:02d}", indice_acumulado=float(100 * nivel)))
    db.commit()
    return p


@pytest.mark.parametrize("suba", ["0", "0.015", "0.04", "0.12"])
def test_gasta_lo_mismo_con_cualquier_inflacion(db, suba):  # noqa: F811
    """Comprar siempre lo mismo da el mismo ritmo y el mismo fin de mes, suban como suban los precios."""
    p = _gasta_lo_mismo(db, suba)
    r = p.fin_de_mes(HOY)
    assert r.ciclos == 12
    for gasto, _ in gasto_cotidiano(db, p.u, r.inicio_ciclo, r.fin_ciclo, HOY).ciclos:
        assert abs(gasto - D("600000")) < 1
    # Faltan 17 días a unos $20.000 por día (los meses tienen de 28 a 31 días)
    assert r.rango.gasto_restante_bajo == D("329000")
    assert r.rango.gasto_restante_alto == D("340000")
    assert D("19000") < r.ritmo_diario_habitual < D("21000")


def test_el_texto_dice_a_precios_de_hoy_solo_si_cambio(db):  # noqa: F811
    p = _gasta_lo_mismo(db, "0.04")
    _gasto(db, p.u, p.banco, D("280000"), date(2026, 12, 12))
    nota = textos_tarjeta(p.fin_de_mes(HOY))["filas"][1]["notas"][0]
    assert nota == "En tus últimos 12 meses fue de unos $19.000 por día, a precios de hoy: venís parejo."


def test_sin_inflacion_cargada_queda_como_esta(db):  # noqa: F811
    p = _gasta_lo_mismo(db, "0")
    _gasto(db, p.u, p.banco, D("280000"), date(2026, 12, 12))
    nota = textos_tarjeta(p.fin_de_mes(HOY))["filas"][1]["notas"][0]
    assert nota == "En tus últimos 12 meses fue de unos $19.000 por día: venís parejo."


def test_falta_la_inflacion_del_ultimo_mes(db):  # noqa: F811
    """Todavía no salió la de noviembre: noviembre queda como está y el resto va hasta octubre."""
    p = _gasta_lo_mismo(db, "0.04")
    db.query(IPCCache).filter(IPCCache.fecha_dato == "2026-11").delete()
    db.commit()
    ciclos = [g for g, _ in gasto_cotidiano(db, p.u, date(2026, 12, 1), date(2026, 12, 31), HOY).ciclos]
    assert abs(ciclos[0] - D("600000")) < 1
    assert all(abs(g - D("576923")) < 1 for g in ciclos[1:])  # 600.000 a precios de octubre


def test_quien_cobra_en_dolares_usa_la_misma_cuenta(db):  # noqa: F811
    """El fin de mes de ¿Me lo puedo permitir? también va a precios de hoy."""
    p = _gasta_lo_mismo(db, "0.04")
    r = p.fin_de_mes(HOY)
    finales = finales_de_quien_cobra_en_dolares(db, p.u, r, HOY)
    assert finales == tuple(f - r.ingreso_esperado for f in r.rango.finales)
    assert len(finales) == 12


# ------------------------------------------------------------------------------
# "Partís de $X libres hoy, ya descontando $Y en pagos pendientes"
# ------------------------------------------------------------------------------

def test_la_tarjeta_nombra_los_pagos_pendientes(db):  # noqa: F811
    p = _gasta_lo_mismo(db, "0")
    libre_antes = p.fin_de_mes(HOY)
    assert libre_antes.total_compromisos_ars == CERO
    texto = textos_tarjeta(libre_antes)["filas"][0]["texto"]
    assert texto.endswith("libres hoy, sin pagos pendientes antes del cierre.")

    _compra(db, p.u, _tarjeta(db, p.u, p.banco), "80000", Moneda.ARS, date(2026, 11, 20))
    r = p.fin_de_mes(HOY)
    assert (r.total_compromisos_ars, r.libre_ars) == (D("80000"), libre_antes.libre_ars - D("80000"))
    texto = textos_tarjeta(r)["filas"][0]["texto"]
    assert texto.endswith("libres hoy, ya descontando $80.000 en pagos pendientes.")
    inicio = get_resumen_completo(db=db, current_user=p.u)["saldo_disponible"]["ars"]
    assert D(str(inicio["saldo_total"])) - D(str(inicio["saldo_disponible"])) == r.total_compromisos_ars


def test_el_mismo_dia_del_cobro_no_se_cuenta_dos_veces(db, monkeypatch):  # noqa: F811
    p = _gasta_lo_mismo(db, "0", cobro_dia=14)
    assert p.fin_de_mes(HOY).ingreso_esperado == CERO
    fijar_hoy(monkeypatch, date(2026, 12, 15))
    assert p.fin_de_mes(date(2026, 12, 15)).ingreso_esperado == CERO
