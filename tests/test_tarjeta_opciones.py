# -*- coding: utf-8 -*-
"""
Opciones de la tarjeta (28/12/2026): a dónde volvió un reintegro, suscripciones en dólares, deuda por resumen
al archivar y el aviso de WhatsApp al borrar una compra ya pagada.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from app.models.billetera import Billetera, EstadoBilletera
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.historial_suscripcion import HistorialSuscripcion
from app.models.suscripcion import EstadoSuscripcion, Suscripcion
from app.models.transaccion import MetodoPago, Transaccion
from app.models.usuario import Moneda
from app.routers.whatsapp.deshacer_corregir import _confirmar_propuesta_deshacer
from app.routers.whatsapp.reintegro_wpp import manejar_reintegro_wpp
from app.services import (
    cobro_suscripcion_service,
    pagos_proximos_service,
    reintegro_service,
    tarjeta_archivada_service,
)
from app.services.conciliacion_service import calcular_saldo_teorico
from app.utils.cuotas import monto_efectivo_cuota
from tests.reloj import fijar_hoy
from tests.test_pago_parcial_un_pago import DICIEMBRE, LEJOS, MONEDAS, NOVIEMBRE, OCTUBRE, Vida
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    ANIO,
    _sqlite_compat,
    db,
    e,
    entorno,
)

ARS, USD = Moneda.ARS, Moneda.USD


@pytest.fixture(autouse=True)
def _varios_saldos(_sqlite_compat, db):  # noqa: F811
    db.execute(text("DROP INDEX uq_saldos_arrastrados_tarjeta_resumen_moneda_activo"))
    db.commit()


def nueva_cuenta(v, nombre="Mercado Pago", moneda=ARS, saldo="1000", **extra):
    c = Billetera(id=uuid4(), usuario_id=v.uid, nombre=nombre, moneda=moneda, saldo_inicial=D(saldo),
                  saldo_actual=D(saldo), fecha_saldo=ANIO[0], estado=EstadoBilletera.ACTIVA,
                  **{"es_inversion": False, **extra})
    v.db.add(c)
    v.db.commit()
    return c


def saldo(v, cuenta):
    v.db.expire_all()
    assert D(cuenta.saldo_actual) == D(calcular_saldo_teorico(v.db, cuenta.id))
    return D(cuenta.saldo_actual)


# ---------------------------------------------------------------- 1. A dónde volvió el reintegro

def reintegrar(v, compra, monto, destino=None, cuenta=None, dia=None, **extra):
    return reintegro_service.registrar_o_actualizar_reintegro(
        v.db, v.uid, compra.id, D(monto), True, dia or compra.fecha, destino=destino,
        billetera_id=cuenta.id if cuenta else None, **extra)


@MONEDAS
def test_reintegro_a_una_cuenta(db, e, monkeypatch, usd):  # noqa: F811
    """Compra de 10.000 con 2.000 de promo que entran en la cuenta: el resumen sigue siendo de 10.000."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    cuenta = nueva_cuenta(v, moneda=v.moneda)
    compra = v.comprar(OCTUBRE, "10000")
    reintegrar(v, compra, "2000", "cuenta", cuenta)
    assert (v.deuda(), saldo(v, cuenta), v.gasto(*ANIO)) == (D(10000), D(3000), D(8000))
    v.pagar(OCTUBRE)
    assert (v.salio(), v.deuda()) == (D(10000), 0)
    reintegro_service.eliminar_reintegro(db, v.uid, compra.id)
    assert (saldo(v, cuenta), v.gasto(*ANIO)) == (D(1000), D(10000))


@MONEDAS
def test_cambiar_de_destino_ida_y_vuelta(db, e, monkeypatch, usd):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    una, otra = nueva_cuenta(v, "Una", v.moneda), nueva_cuenta(v, "Otra", v.moneda)
    compra = v.comprar(OCTUBRE, "10000")

    def ver():
        return v.deuda(), saldo(v, una), saldo(v, otra), v.gasto(*ANIO)

    reintegrar(v, compra, "2000")
    assert ver() == (D(8000), D(1000), D(1000), D(8000))
    reintegrar(v, compra, "2000", "cuenta", una)
    assert ver() == (D(10000), D(3000), D(1000), D(8000))
    reintegrar(v, compra, "2500")  # corregir el monto no lo mueve de lugar
    assert ver() == (D(10000), D(3500), D(1000), D(7500))
    reintegrar(v, compra, "2500", "cuenta", otra)
    assert ver() == (D(10000), D(1000), D(3500), D(7500))
    reintegrar(v, compra, "2500", "resumen")
    assert ver() == (D(7500), D(1000), D(1000), D(7500))


def test_cuentas_que_no_sirven(db, e, monkeypatch):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e)
    compra = v.comprar(OCTUBRE, "10000")
    reintegrar(v, compra, "2000")
    foto = v.foto()
    malas = [
        (None, "Elegí a qué cuenta entró el reintegro."),
        (e["usd"], "Elegí una cuenta en pesos."),
        (nueva_cuenta(v, "FCI", es_inversion=True), "Elegí a qué cuenta entró el reintegro."),
    ]
    for cuenta, mensaje in malas:
        with pytest.raises(HTTPException) as error:
            reintegrar(v, compra, "2000", "cuenta", cuenta)
        assert (error.value.status_code, error.value.detail) == (400, mensaje)
        db.rollback()
        assert v.foto() == foto  # el reintegro que ya estaba no se pierde


def test_recuerda_el_ultimo_de_cada_tarjeta(db, e, monkeypatch):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v, d = Vida(db, e), Vida(db, e, usd=True)
    mp = nueva_cuenta(v)

    def recordado(vida):
        destino, cuenta = reintegro_service.destino_recordado(db, vida.uid, vida.tarjeta.id)
        return destino, cuenta.id if cuenta else None

    assert recordado(v) == ("resumen", None)
    primera, segunda = v.comprar(OCTUBRE, "10000"), v.comprar(OCTUBRE, "5000", dias=1)
    reintegrar(v, primera, "2000", "cuenta", mp)
    assert (recordado(v), recordado(d)) == (("cuenta", mp.id), ("resumen", None))
    opciones = reintegro_service.opciones_resumen_reintegro(db, v.uid, segunda.id)
    assert (opciones["destino"], opciones["billetera_id"]) == ("cuenta", mp.id)
    db.execute(text("UPDATE transacciones SET fecha_creacion = '2020-01-01 00:00:00'"))
    db.commit()
    reintegrar(v, segunda, "500", "resumen")
    assert recordado(v) == ("resumen", None)
    reintegro_service.eliminar_reintegro(db, v.uid, segunda.id)
    assert recordado(v) == ("cuenta", mp.id)
    mp.estado = EstadoBilletera.ARCHIVADA
    db.commit()
    assert recordado(v) == ("resumen", None)


@pytest.fixture
def mensajes(monkeypatch):
    lista = []
    monkeypatch.setattr("app.services.whatsapp_service.enviar_whatsapp", lambda to, text, **k: lista.append(text) or True)
    return lista


def test_whatsapp_usa_el_recordado_y_dice_la_cuenta(db, e, monkeypatch, mensajes):  # noqa: F811
    v = Vida(db, e)
    mp = nueva_cuenta(v)
    vieja = v.comprar(OCTUBRE, "10000", desc="Farmacity")
    fijar_hoy(monkeypatch, vieja.fecha + timedelta(days=2))
    v.comprar(OCTUBRE, "20000", desc="Kuma")
    assert manejar_reintegro_wpp("me devolvieron 1000 de kuma", e["usuario"], db, "5491112345678")
    assert mensajes[-1].startswith("Listo, anoté el reintegro de $1.000 de Kuma (23/10).\n")
    reintegrar(v, vieja, "2000", "cuenta", mp)
    v.comprar(OCTUBRE, "30000", desc="Coppel")
    assert manejar_reintegro_wpp("me devolvieron 3000 de coppel", e["usuario"], db, "5491112345678")
    assert mensajes[-1].startswith("Listo, anoté el reintegro de $3.000 de Coppel (23/10) en Mercado Pago.\n")
    assert len(mensajes) == 2
    assert saldo(v, mp) == D(6000)


# ---------------------------------------------------------------- 2. Archivar: la deuda de cada resumen

@pytest.mark.parametrize("compras, devuelto, resumen, queda", [
    ([(OCTUBRE, "10000"), (NOVIEMBRE, "10000")], "30000", NOVIEMBRE, "10000"),   # el ejemplo de la revisión
    ([(OCTUBRE, "10000"), (NOVIEMBRE, "10000")], "15000", OCTUBRE, "5000"),      # lo que sobra baja el que sigue
    ([(OCTUBRE, "10000"), (NOVIEMBRE, "10000")], "4000", NOVIEMBRE, "16000"),
    ([(OCTUBRE, "10000"), (DICIEMBRE, "10000")], "30000", NOVIEMBRE, "10000"),
    ([(OCTUBRE, "10000")], "10000", OCTUBRE, "0"),
])
@MONEDAS
def test_la_devolucion_de_un_resumen_no_tapa_la_deuda_del_anterior(  # noqa: F811
    db, e, monkeypatch, usd, compras, devuelto, resumen, queda,
):
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    grande = v.comprar(OCTUBRE, "50000", dias=3)
    v.pagar(OCTUBRE)
    for n, (r, m) in enumerate(compras):
        v.comprar(r, m, dias=n)
    v.reintegro(grande, devuelto, dia=v.vencs[OCTUBRE] + timedelta(days=1), resumen="siguiente")
    for cuota in v.cuotas():
        if monto_efectivo_cuota(cuota) < 0:
            cuota.fecha_vencimiento = v.vencs[resumen]
    db.commit()
    clave = "USD" if usd else "ARS"
    assert tarjeta_archivada_service.deuda_pendiente(db, v.tarjeta)[clave] == D(queda)


def suscribir(v, nombre="Netflix", monto="10", moneda=USD, con_tarjeta=True, cuenta=None, cobro=None,
              estado=EstadoSuscripcion.ACTIVA):
    s = Suscripcion(id=uuid4(), usuario_id=v.uid, nombre=nombre, frecuencia="mensual", proximo_cobro=cobro or ANIO[1],
                    estado=estado, tarjeta_id=v.tarjeta.id if con_tarjeta else None,
                    billetera_id=cuenta.id if cuenta else None)
    v.db.add(s)
    v.db.flush()
    v.db.add(HistorialSuscripcion(id=uuid4(), suscripcion_id=s.id, monto=D(monto), moneda=moneda, vigente_desde=ANIO[0]))
    v.db.commit()
    return s


def test_suscripciones_que_se_siguen_cobrando_con_la_tarjeta(db, e):  # noqa: F811
    v, d = Vida(db, e), Vida(db, e, usd=True)
    assert tarjeta_archivada_service.suscripciones_activas(db, v.tarjeta) == []
    suscribir(v, "Spotify")
    suscribir(v, "Netflix")
    suscribir(v, "HBO", estado=EstadoSuscripcion.PAUSADA)
    suscribir(d, "Steam")
    suscribir(v, "Gimnasio", con_tarjeta=False, cuenta=v.cuenta)
    assert tarjeta_archivada_service.suscripciones_activas(db, v.tarjeta) == ["Netflix", "Spotify"]


# ---------------------------------------------------------------- 3. Suscripciones en dólares

def dolar(db, dia, venta="1000"):  # noqa: F811
    db.add(CotizacionDolar(fecha=dia, tipo="oficial", compra=D(venta), venta=D(venta), promedio=D(venta)))
    db.commit()


@pytest.mark.parametrize("con_dolar", [True, False])
def test_con_tarjeta_entra_al_resumen_en_dolares(db, e, monkeypatch, con_dolar):  # noqa: F811
    v = Vida(db, e)
    hoy = date(2026, 10, 5)
    fijar_hoy(monkeypatch, hoy)
    if con_dolar:
        dolar(db, hoy)
    s = suscribir(v, monto="9.99", cobro=hoy)
    cobro_suscripcion_service._cobrar_suscripcion(db, s, hoy)
    db.commit()
    compra = db.scalars(select(Transaccion).where(
        Transaccion.suscripcion_id == s.id, Transaccion.es_padre_cuotas.is_(True))).one()
    assert (compra.monto, compra.moneda, compra.moneda_original, compra.metodo_pago) == (
        D("9.99"), USD, None, MetodoPago.CREDITO)
    assert tarjeta_archivada_service.deuda_pendiente(db, v.tarjeta) == {"ARS": 0, "USD": D("9.99")}


@pytest.mark.parametrize("tiene_dolares, con_tarjeta, pesos, dolares", [
    (True, False, "10000", "0"),    # se cobra en pesos aunque tenga dólares guardados
    (False, False, "10000", "0"),
    (True, True, "0", "10"),        # con tarjeta: primero los dólares propios
    (False, True, "13000", "0"),    # con tarjeta y sin dólares: pesos con el 30%
])
def test_plata_libre_con_una_suscripcion_en_dolares(  # noqa: F811
    db, e, monkeypatch, tiene_dolares, con_tarjeta, pesos, dolares,
):
    v = Vida(db, e)
    hoy = date(2026, 10, 1)
    fijar_hoy(monkeypatch, hoy)
    dolar(db, hoy)
    if not tiene_dolares:
        e["usd"].saldo_actual = e["usd"].saldo_inicial = D(0)
        db.commit()

    def libre():
        r = pagos_proximos_service.calcular_disponible_libre(db, e["usuario"], date(2026, 11, 30), hoy)
        return D(str(r["ars"]["saldo_disponible"])), D(str(r["usd"]["saldo_disponible"]))

    antes = libre()
    suscribir(v, con_tarjeta=con_tarjeta, cuenta=None if con_tarjeta else v.cuenta, cobro=date(2026, 10, 10))
    despues = libre()
    meses = 1 if con_tarjeta else round((antes[0] - despues[0]) / D(pesos))
    assert meses in (1, 2)
    assert (antes[0] - despues[0], antes[1] - despues[1]) == (D(pesos) * meses, D(dolares) * meses)
    # El impuesto se muestra solo si se suma: con débito ya viene adentro del precio.
    r = pagos_proximos_service.calcular_disponible_libre(db, e["usuario"], date(2026, 11, 30), hoy)
    impuestos = {c["percepcion"] for c in r["ars"]["compromisos"] if c["tipo"] == "dolares_con_pesos"}
    assert impuestos == (set() if D(pesos) == 0 else {30} if con_tarjeta else {None})


# ---------------------------------------------------------------- 4. Borrar por WhatsApp una compra ya pagada

LINEA = "Quedó de más en el pago del resumen: corregilo en miargentum.com"


@pytest.mark.parametrize("paga", [True, False])
@pytest.mark.parametrize("en_lote", [True, False])
def test_borrar_por_whatsapp_avisa_si_quedo_de_mas(db, e, monkeypatch, paga, en_lote):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e)
    v.comprar(OCTUBRE, "10000")
    mala = v.comprar(OCTUBRE, "6000", dias=1, desc="Kuma")
    otra = v.comprar(OCTUBRE, "500", dias=2, desc="Kiosco")
    if paga:
        v.pagar(OCTUBRE)
    salio = v.salio()
    entidades = {"lote_ids": [str(mala.id), str(otra.id)]} if en_lote else {"transaccion_id": str(mala.id)}
    db.add(ConversacionWpp(
        id=uuid4(), usuario_id=v.uid, mensaje_usuario="borrá eso", tipo_mensaje=TipoMensajeWpp.TEXTO,
        mensaje_bot="¿Borro?", intent_detectado="deshacer", slot_filling_activo=False, entidades=entidades,
        confianza=D("0.950"), fecha=datetime.now(timezone.utc)))
    db.commit()
    _, texto, _ = _confirmar_propuesta_deshacer(e["usuario"], db)
    db.commit()
    primera = "Listo, borré los 2 gastos." if en_lote else "Listo, lo borré."
    assert texto.splitlines() == ([primera, LINEA] if paga else [primera]) and len(LINEA) <= 90
    assert v.deuda() == (0 if paga else 10000 if en_lote else 10500)
    assert v.salio() == salio  # el pago no se toca