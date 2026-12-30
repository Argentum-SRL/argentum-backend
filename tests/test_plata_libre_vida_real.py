# -*- coding: utf-8 -*-
"""
tests/test_plata_libre_vida_real.py — Plata libre con tarjeta en dos monedas y suscripciones
(auditoría de vida real, T1 y T6), y los textos de fin de mes por la web y WhatsApp.

Hoy es 14/12/2026 y el ciclo va del 1/12 al 31/12. La tarjeta cierra el 5 y vence el 20.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D
import uuid

import pytest

from app.core.reglas_texto_web import problemas_texto_web
from app.models.categoria import Categoria
from app.models.historial_suscripcion import HistorialSuscripcion
from app.models.subcategoria import Subcategoria
from app.models.suscripcion import EstadoSuscripcion, Suscripcion
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
)
from app.models.usuario import Moneda
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import fin_de_mes_service, pagos_proximos_service, transaccion_service
from app.services.fin_de_mes_textos import mensaje_wpp, textos_tarjeta
from app.services.pago_resumen_service import pagar_resumen_tarjeta
from app.services.permitirse_service import calcular_puede_permitirse
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona, dias, historia
from tests.test_v7_personas_cuentas import (  # noqa: F401
    FIN_CICLO, HOY, _compat, _cuenta, _gasto, _usuario, db,
)

SALDO = D("500000")


def _tarjeta(db, u, cuenta, moneda=Moneda.ARS, estado=EstadoTarjeta.ACTIVA):  # noqa: F811
    t = TarjetaCredito(
        id=uuid.uuid4(), usuario_id=u.id, billetera_id=cuenta.id, nombre="Visa",
        red=RedTarjeta.VISA, dia_cierre=5, dia_vencimiento=20, regla_cierre="dia_fijo",
        moneda=moneda, percepcion_moneda_extranjera=D("30"), estado=estado,
    )
    db.add(t)
    db.commit()
    return t


def _compra(db, u, t, monto, moneda, f):  # noqa: F811
    cat = db.query(Categoria).filter(Categoria.nombre == "Alimentación").one()
    return transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=moneda, fecha=f, descripcion="Compra",
        categoria_id=cat.id, metodo_pago=MetodoPago.CREDITO, billetera_id=t.billetera_id,
        tarjeta_id=t.id, es_padre_cuotas=True, origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        info_cuotas=InfoCuotas(cantidad_cuotas=1, cuota_inicial=1, monto_total=D(monto)),
    ))


def _suscripcion(db, u, monto, moneda, cobro, tarjeta=None, cuenta=None):  # noqa: F811
    s = Suscripcion(
        id=uuid.uuid4(), usuario_id=u.id, nombre="ChatGPT", frecuencia="mensual", proximo_cobro=cobro,
        estado=EstadoSuscripcion.ACTIVA, tarjeta_id=tarjeta.id if tarjeta else None,
        billetera_id=cuenta.id if cuenta else None,
    )
    db.add(s)
    db.flush()
    db.add(HistorialSuscripcion(
        id=uuid.uuid4(), suscripcion_id=s.id, monto=D(monto), moneda=moneda, vigente_desde=date(2026, 11, 1),
    ))
    db.commit()
    return s


def _libre(db, u, hoy=HOY, fin=FIN_CICLO):  # noqa: F811
    d = pagos_proximos_service.calcular_disponible_libre(db, u, fin, hoy)
    return D(str(d["ars"]["saldo_disponible"])), D(str(d["usd"]["saldo_disponible"]))


def _proximos(db, u, hoy=HOY, fin=FIN_CICLO):  # noqa: F811
    return sorted((p["moneda"], D(str(p["monto"])))
                  for p in pagos_proximos_service.listar_pagos_proximos(db, u, fin, hoy))


@pytest.fixture
def con_resumen(db):  # noqa: F811
    """$500.000 y US$300; el resumen que vence el 20/12 tiene $50.000 y US$100."""
    u = _usuario(db, "PL")
    pesos = _cuenta(db, u, "Galicia", Moneda.ARS, SALDO, es_principal=True)
    dolares = _cuenta(db, u, "Dólares", Moneda.USD, D("300"))
    db.commit()
    t = _tarjeta(db, u, pesos)
    _compra(db, u, t, "100", Moneda.USD, date(2026, 11, 20))
    _compra(db, u, t, "50000", Moneda.ARS, date(2026, 11, 21))
    return u, t, pesos, dolares


# ------------------------------------------------------------------------------
# T1 — Pagar una moneda del resumen no borra lo que falta en la otra
# ------------------------------------------------------------------------------

def test_paga_solo_los_pesos_y_siguen_los_dolares(db, con_resumen):  # noqa: F811
    u, t, _, _ = con_resumen
    antes = _libre(db, u)
    solo_dolares = [x for x in _proximos(db, u) if x != ("ARS", D("50000"))]
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, moneda=Moneda.ARS)
    assert _libre(db, u) == antes
    assert _proximos(db, u) == solo_dolares != []


def test_paga_solo_los_dolares_y_siguen_los_pesos(db, con_resumen):  # noqa: F811
    u, t, _, dolares = con_resumen
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, moneda=Moneda.USD, billetera_id=dolares.id)
    assert _proximos(db, u) == [("ARS", D("50000"))]
    assert _libre(db, u) == (D("450000"), D("200"))


def test_paga_los_dolares_con_pesos_y_siguen_los_pesos(db, con_resumen):  # noqa: F811
    """El pago sale en pesos, pero cubre la parte en dólares: los $50.000 siguen."""
    u, t, pesos, _ = con_resumen
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, moneda=Moneda.USD, pesificar=True)
    assert _proximos(db, u) == [("ARS", D("50000"))]
    db.refresh(pesos)
    assert _libre(db, u) == (pesos.saldo_actual - D("50000"), D("300"))


@pytest.mark.parametrize("primero", [Moneda.ARS, Moneda.USD])
def test_paga_las_dos_monedas_y_no_queda_nada(db, con_resumen, primero):  # noqa: F811
    u, t, _, dolares = con_resumen
    segundo = Moneda.USD if primero == Moneda.ARS else Moneda.ARS
    for m in (primero, segundo):
        pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, fecha_resumen=date(2026, 12, 20), moneda=m,
                              billetera_id=dolares.id if m == Moneda.USD else None)
    assert _proximos(db, u) == []
    assert _libre(db, u) == (D("450000"), D("200"))


def test_lo_que_falta_sigue_despues_de_vencer(db, con_resumen, monkeypatch):  # noqa: F811
    """Pagó los pesos y pasó el 20/12: los dólares sin pagar siguen a la vista."""
    u, t, _, _ = con_resumen
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, moneda=Moneda.ARS)
    antes = _libre(db, u)
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    assert _libre(db, u, date(2026, 12, 22)) == antes


def test_resumen_de_una_sola_moneda_igual_que_antes(db):  # noqa: F811
    u = _usuario(db, "UM")
    g = _cuenta(db, u, "Galicia", Moneda.ARS, SALDO, es_principal=True)
    db.commit()
    t = _tarjeta(db, u, g)
    _compra(db, u, t, "50000", Moneda.ARS, date(2026, 11, 21))
    assert _libre(db, u)[0] == D("450000")
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, moneda=Moneda.ARS)
    assert (_libre(db, u)[0], _proximos(db, u)) == (D("450000"), [])


# ------------------------------------------------------------------------------
# Resumen pagado en parte — lo que falta no vuelve a ser plata libre al vencer
# ------------------------------------------------------------------------------

VENCE = date(2026, 12, 20)


def _dia_por_dia(db, u, monkeypatch, desde, hasta):  # noqa: F811
    """Plata libre (pesos, dólares) de cada día, con el ciclo de cada mes."""
    libres = {}
    for hoy in dias(desde, hasta):
        fijar_hoy(monkeypatch, hoy)
        fin = date(2026, 12, 31) if hoy.month == 12 else date(2027, 1, 31)
        libres[hoy] = _libre(db, u, hoy, fin)
    return libres


@pytest.mark.parametrize("pagado", ["0", "10000", "40000", "99999"])
def test_pagado_en_parte_sigue_descontado_despues_de_vencer(db, monkeypatch, pagado):  # noqa: F811
    """Debe $100.000: pague lo que pague, hasta que cierre el mes que viene le quedan $400.000 libres."""
    u = _usuario(db, "PP")
    g = _cuenta(db, u, "Galicia", Moneda.ARS, SALDO, es_principal=True)
    db.commit()
    t = _tarjeta(db, u, g)
    _compra(db, u, t, "100000", Moneda.ARS, date(2026, 11, 20))
    if D(pagado):
        pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, fecha_resumen=VENCE, moneda=Moneda.ARS,
                              monto=D(pagado))
    libres = _dia_por_dia(db, u, monkeypatch, HOY, date(2027, 1, 19))
    assert set(libres.values()) == {(D("400000"), D("0"))}, libres
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    assert _proximos(db, u, date(2026, 12, 22)) == [("ARS", D("100000") - D(pagado))]


def test_las_dos_monedas_pagadas_en_parte(db, con_resumen, monkeypatch):  # noqa: F811
    """Debe $50.000 y US$100; pagó $20.000 y US$40."""
    u, t, _, dolares = con_resumen
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, fecha_resumen=VENCE, moneda=Moneda.ARS, monto=D("20000"))
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, fecha_resumen=VENCE, moneda=Moneda.USD, monto=D("40"),
                          billetera_id=dolares.id)
    libres = _dia_por_dia(db, u, monkeypatch, HOY, date(2027, 1, 19))
    assert set(libres.values()) == {(D("450000"), D("200"))}, libres


def test_paga_lo_que_faltaba_despues_de_vencer(db, monkeypatch):  # noqa: F811
    u = _usuario(db, "PD")
    g = _cuenta(db, u, "Galicia", Moneda.ARS, SALDO, es_principal=True)
    db.commit()
    t = _tarjeta(db, u, g)
    _compra(db, u, t, "100000", Moneda.ARS, date(2026, 11, 20))
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=HOY, fecha_resumen=VENCE, moneda=Moneda.ARS, monto=D("40000"))
    hoy = date(2026, 12, 23)
    fijar_hoy(monkeypatch, hoy)
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=hoy, fecha_resumen=VENCE, moneda=Moneda.ARS)
    assert (_libre(db, u, hoy)[0], _proximos(db, u, hoy)) == (D("400000"), [])


def test_adelanto_del_resumen_que_vence_en_enero_no_resta_en_diciembre(db, monkeypatch):  # noqa: F811
    """Compró el 10/12 (vence el 20/1) y adelantó una parte el 22/12: lo que falta es de enero."""
    u = _usuario(db, "AE")
    g = _cuenta(db, u, "Galicia", Moneda.ARS, SALDO, es_principal=True)
    db.commit()
    t = _tarjeta(db, u, g)
    _compra(db, u, t, "100000", Moneda.ARS, date(2026, 12, 10))
    hoy = date(2026, 12, 22)
    fijar_hoy(monkeypatch, hoy)
    pagar_resumen_tarjeta(db, u.id, t.id, fecha_pago=hoy, fecha_resumen=date(2027, 1, 20), moneda=Moneda.ARS,
                          monto=D("40000"))
    assert (_libre(db, u, hoy)[0], _proximos(db, u, hoy)) == (D("460000"), [])
    assert _libre(db, u, date(2027, 1, 1), date(2027, 1, 31))[0] == D("400000")


# ------------------------------------------------------------------------------
# T6 — La suscripción con tarjeta cuenta cuando se paga el resumen
# ------------------------------------------------------------------------------

@pytest.fixture
def con_cuenta(db):  # noqa: F811
    u = _usuario(db, "SU")
    pesos = _cuenta(db, u, "Galicia", Moneda.ARS, SALDO, es_principal=True)
    db.commit()
    return u, pesos


@pytest.mark.parametrize("monto,moneda", [("20", Moneda.USD), ("15000", Moneda.ARS)])
def test_suscripcion_cuyo_resumen_vence_despues_del_ciclo(db, con_cuenta, monto, moneda):  # noqa: F811
    """Se cobra el 18/12, después del cierre del 5/12: se paga el 20/1."""
    u, pesos = con_cuenta
    _suscripcion(db, u, monto, moneda, date(2026, 12, 18), tarjeta=_tarjeta(db, u, pesos))
    assert (_libre(db, u), _proximos(db, u)) == ((SALDO, D("0")), [])


def test_suscripcion_cuyo_resumen_vence_dentro_del_ciclo(db, con_cuenta):  # noqa: F811
    """El 2/12, con cobro el 4/12, entra en el resumen que vence el 20/12."""
    u, pesos = con_cuenta
    _suscripcion(db, u, "15000", Moneda.ARS, date(2026, 12, 4), tarjeta=_tarjeta(db, u, pesos))
    hoy = date(2026, 12, 2)
    assert _libre(db, u, hoy)[0] == D("485000")
    assert _proximos(db, u, hoy) == [("ARS", D("15000"))]


def test_suscripcion_debitada_de_la_cuenta_sigue_igual(db, con_cuenta):  # noqa: F811
    u, pesos = con_cuenta
    _suscripcion(db, u, "15000", Moneda.ARS, date(2026, 12, 18), cuenta=pesos)
    assert _libre(db, u)[0] == D("485000")


def test_suscripcion_en_tarjeta_pausada(db, con_cuenta):  # noqa: F811
    u, pesos = con_cuenta
    inactiva = next(e for e in EstadoTarjeta if e != EstadoTarjeta.ACTIVA)
    _suscripcion(db, u, "15000", Moneda.ARS, date(2026, 12, 18),
                 tarjeta=_tarjeta(db, u, pesos, estado=inactiva))
    assert _libre(db, u)[0] == SALDO


# ------------------------------------------------------------------------------
# Lo mismo por la web, por WhatsApp y en ¿Me lo puedo permitir?
# ------------------------------------------------------------------------------

def _persona_completa(db, cobros, gasto="10000"):  # noqa: F811
    """Con cobros y gastos de varios meses, para que fin de mes tenga su rango."""
    p = Persona(db).cobra(*cobros)
    for m in range(6, 13):
        for d in (2, 6, 10, 14, 18, 22, 26):
            f = date(2026, m, d)
            if f <= HOY:
                _gasto(db, p.u, p.cuenta, D(gasto), f)
    return p


def _textos(r):
    t = textos_tarjeta(r)
    assert t is not None, r.estado
    sueltos = [t["subtitulo"], t["linea_cobro"], *(n for f in t["filas"] for n in [f["texto"], *f["notas"]])]
    for x in filter(None, sueltos):
        assert problemas_texto_web(x) == [], x
    msj = mensaje_wpp(r)
    assert all(len(linea) <= 90 for linea in msj.split("\n")), msj
    return t, msj


def test_textos_con_el_sueldo_atrasado(db):  # noqa: F811
    p = _persona_completa(db, historia(10))
    t, msj = _textos(p.fin_de_mes(HOY))
    assert t["subtitulo"] == "Es con lo que llegarías al 31/12, contando tu cobro del 10/12, que todavía no entró."
    assert "Suma tu cobro habitual del 10/12, que todavía no entró: +$1.000.000." in t["filas"][0]["notas"]
    assert t["linea_cobro"] is None
    assert "Cuento tu cobro del 10/12, que todavía no entró." in msj.split("\n")


def test_textos_con_varios_cobros(db):  # noqa: F811
    cobros = [(date(2026, 7, 3 + 7 * 0), D("250000"))]
    cobros = [(date.fromordinal(date(2026, 7, 3).toordinal() + 7 * i), D("250000")) for i in range(24)]
    p = _persona_completa(db, [c for c in cobros if c[0] <= HOY])
    r = p.fin_de_mes(HOY)
    assert (r.cobros_en_ciclo, r.ingreso_esperado) == (2, D("500000"))  # 18/12 y 25/12
    t, _ = _textos(r)
    assert t["subtitulo"] == "Es con lo que llegarías al 31/12, contando los 2 cobros que te faltan."
    assert "Suma los 2 cobros habituales que te faltan: +$500.000." in t["filas"][0]["notas"]


def test_textos_con_un_cobro_en_fecha_no_cambian(db):  # noqa: F811
    p = _persona_completa(db, historia(20))
    r = p.fin_de_mes(HOY)
    t, msj = _textos(r)
    assert t["subtitulo"] == "Es con lo que llegarías al 31/12, contando tu cobro del 20/12."
    assert "Suma tu cobro habitual del 20/12: +$1.000.000." in t["filas"][0]["notas"]
    # Sin nada que pagar antes del 20/12 sale igual al libre de hoy: la tarjeta no lo repite (S6)
    assert t["linea_cobro"] is None
    assert "Hasta tu cobro del 20/12 te quedan " in msj


def test_me_lo_puedo_permitir_no_cambia_por_un_atraso(db, monkeypatch):  # noqa: F811
    """El sueldo del 10 no entró: la respuesta es la misma el 9 y el 14. Sin él, cambia."""
    p = _persona_completa(db, historia(10), gasto="50000")
    finales = {}
    for hoy in dias(date(2026, 12, 9), HOY):
        fijar_hoy(monkeypatch, hoy)
        r = p.fin_de_mes(hoy)
        assert r.ingreso_esperado == D("1000000"), hoy
        res = calcular_puede_permitirse(p.u.id, 100000, "contado", db=db, hoy=hoy)
        finales[hoy] = res["resultado"]
    assert len(set(finales.values())) == 1, finales


def test_whatsapp_usa_el_mismo_numero(db):  # noqa: F811
    from app.routers.whatsapp.enriquecedores import enriquecer_respuesta_por_intent

    p = _persona_completa(db, historia(10))
    ia = {}
    enriquecer_respuesta_por_intent(
        intent_detectado="consultar_proyeccion", resultado_ia=ia,
        mensaje_texto="¿cómo llego a fin de mes?", usuario=p.u, db=db,
    )
    assert ia["respuesta_usuario"] == mensaje_wpp(fin_de_mes_service.calcular_fin_de_mes(db, p.u, hoy=HOY))
