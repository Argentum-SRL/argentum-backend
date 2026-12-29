"""
tests/test_cobros_s1.py — Pruebas del paso S1 de sueldos y ciclos (tareas A a J).

Todo se prueba a través de las funciones públicas con base SQLite en memoria y feriados fijos.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
import uuid

import pytest

from app.core.reglas_texto_web import problemas_texto_web
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.ajuste_saldo import AjusteSaldo
from app.models.categoria import Categoria
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.factura import Factura
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.subcategoria import Subcategoria
from app.models.tools import IPCCache
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import CicloTipo, Moneda
from app.routers.whatsapp.aviso_fin_de_mes_wpp import agregar_aviso_fin_de_mes
from app.services import (
    cobros_esperados_service,
    dias_habiles_service,
    pagos_proximos_service,
    whatsapp_service,
)
from app.services.aviso_fin_de_mes_service import (
    avisar_fin_de_mes,
    avisos_que_corresponden,
    faltante_por_fechas,
    texto_aviso_fin_de_mes,
)
from app.services.cobros_aprendidos_service import (
    lo_mas_bajo,
    lo_que_suele_cobrar,
    proxima_fecha_aguinaldo,
)
from app.services.ajuste_saldo_service import registrar_control
from app.services.cobros_esperados_service import cobros_pendientes
from app.services.deudas.altas import crear_adelanto, proximo_cobro
from app.services.deudas.falta_plata import me_falta_plata
from app.services.fin_de_mes_service import calcular_fin_de_mes, redondear_mil
from app.services.fin_de_mes_textos import mensaje_wpp, textos_tarjeta
from app.services.gasto_cotidiano_service import gasto_cotidiano
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from app.services.pagos_proximos_service import listar_pagos_proximos
from app.services.permitirse_dolares import movimientos_dolares_en_pesos
from app.services.permitirse_service import calcular_puede_permitirse, recolectar
from app.services.whatsapp_service import buzon_de_respuesta, enviar_whatsapp
from app.utils.fecha import TZ_ARGENTINA
from tests.personas_cobro import FERIADOS, P
from tests.personas_cobro3 import P3
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_v7_personas_cuentas import _compat, _cuenta, _usuario, db  # noqa: F401

D = Decimal
MILLON = D("1000000")


@pytest.fixture(autouse=True)
def feriados_fijos(_compat):  # noqa: F811
    """Carga los feriados fijos de prueba en _feriados_cache y restaura al terminar."""
    cache_anterior = {
        anio: list(fechas)
        for anio, fechas in dias_habiles_service._feriados_cache.items()
    }
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2029):
        dias_habiles_service._feriados_cache[anio] = [
            fecha for fecha in FERIADOS if fecha.year == anio
        ]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_anterior)


def _cat_y_sub(db, tipo: str, sub_nombre: str, cat_nombre: str | None = None):  # noqa: F811
    """Resuelve (categoria_id, subcategoria_id) del catálogo ya sembrado."""
    query = (
        db.query(Subcategoria)
        .join(Categoria, Categoria.id == Subcategoria.categoria_id)
        .filter(Subcategoria.nombre == sub_nombre, Categoria.tipo == tipo)
    )
    if cat_nombre is not None:
        query = query.filter(Categoria.nombre == cat_nombre)
    sub = query.one()
    return sub.categoria_id, sub.id


def _agregar_tx(
    db,  # noqa: F811
    usuario,
    cuenta,
    tipo: TipoTransaccion,
    fecha: date,
    monto: Decimal,
    sub_nombre: str,
    cat_nombre: str | None = None,
    moneda: Moneda = Moneda.ARS,
    descripcion: str | None = None,
    fecha_creacion: datetime | None = None,
) -> Transaccion:
    """Agrega una transacción confirmada en la base en memoria."""
    cat_id, sub_id = _cat_y_sub(db, tipo.value, sub_nombre, cat_nombre)
    tx = Transaccion(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        billetera_id=cuenta.id,
        tipo=tipo,
        monto=monto,
        moneda=moneda,
        fecha=fecha,
        descripcion=descripcion or sub_nombre,
        categoria_id=cat_id,
        subcategoria_id=sub_id,
        metodo_pago=MetodoPago.TRANSFERENCIA if tipo == TipoTransaccion.INGRESO else MetodoPago.DEBITO,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    if fecha_creacion is not None:
        tx.fecha_creacion = fecha_creacion
    db.add(tx)
    return tx


def _armar_usuario(
    db,  # noqa: F811
    clave: str,
    ciclo_tipo: str = "dia_fijo",
    ciclo_valor: str = "1",
    saldo_ars: Decimal = D("0"),
    saldo_usd: Decimal | None = None,
):
    """Crea un usuario con su cuenta en pesos (y opcionalmente otra en dólares)."""
    u = _usuario(db, clave)
    u.ciclo_tipo = CicloTipo(ciclo_tipo)
    u.ciclo_valor = ciclo_valor
    cta_ars = _cuenta(db, u, "Galicia", Moneda.ARS, saldo_ars, es_principal=True)
    cta_usd = (
        _cuenta(db, u, "Galicia USD", Moneda.USD, saldo_usd)
        if saldo_usd is not None
        else None
    )
    db.commit()
    return u, cta_ars, cta_usd


# ==============================================================================
# A. TECHO DE COBROS, TARJETA, WHATSAPP Y PERMITIRSE
# ==============================================================================


def test_a_techo_por_bloques_tarjeta_y_whatsapp_coinciden(db, monkeypatch):  # noqa: F811
    """Bloques de 300, 450 y 380 mil al 10/12 con $80.000 y sin gastos: techo 315.000."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)
    u, cta, _ = _armar_usuario(db, "A1", saldo_ars=D("80000"))

    # Movimiento el 1/9 para que haya 3 ciclos cerrados (sep, oct, nov) sin afectar el techo (>50d)
    _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, 9, 1), D("1000"), "Cobros de personas")

    # Cobro inicial 90 días atrás para cubrir exactamente 3 bloques enteros de 30 días
    _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, 9, 11), D("1000"), "Freelance y changas")
    # Bloque 2 (12/09 a 11/10): 300.000
    for f in (date(2026, 9, 13), date(2026, 9, 14), date(2026, 9, 25), date(2026, 10, 7), date(2026, 10, 8)):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, f, D("60000"), "Freelance y changas")
    # Bloque 1 (12/10 a 10/11): 450.000
    for f in (date(2026, 10, 12), date(2026, 10, 23), date(2026, 10, 24), date(2026, 10, 25), date(2026, 11, 9)):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, f, D("90000"), "Freelance y changas")
    # Bloque 0 (11/11 a 10/12): 380.000
    for f in (date(2026, 11, 12), date(2026, 11, 13), date(2026, 11, 28), date(2026, 12, 8), date(2026, 12, 9)):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, f, D("76000"), "Freelance y changas")
    db.commit()

    res = calcular_fin_de_mes(db, u, hoy=hoy)

    assert res.estado == "completo"
    assert res.ingreso_esperado == D("0")
    assert res.ingreso_posible == D("315000.00")
    assert res.rango_bajo == D("80000")
    assert res.rango_alto == D("395000")
    assert all(final == D("80000.00") for final in res.rango.finales)

    nota_esperada = "Suele entrarte algo más, hasta $315.000. No lo cuento como seguro."
    tarjeta = textos_tarjeta(res)
    assert tarjeta is not None
    assert tarjeta["monto"] == "Entre $80.000 y $395.000"
    notas_cuenta = tarjeta["filas"][0]["notas"]
    assert nota_esperada in notas_cuenta
    assert notas_cuenta.index(nota_esperada) < next(
        i for i, n in enumerate(notas_cuenta) if n.startswith("Resta ")
    )
    assert problemas_texto_web(nota_esperada) == []

    msg = mensaje_wpp(res)
    lineas_wpp = msg.split("\n")
    assert lineas_wpp[0] == "Llegarías al 31/12 con entre $80.000 y $395.000."
    assert nota_esperada in lineas_wpp
    assert problemas_texto_wpp(msg) == []


def test_a_sueldo_unico_y_parejo_sin_nota_techo(db, monkeypatch):  # noqa: F811
    """Con sueldo único y parejo, ingreso_posible == ingreso_esperado y la nota no aparece."""
    hoy = date(2026, 12, 1)
    fijar_hoy(monkeypatch, hoy)
    u, cta, _ = _armar_usuario(db, "A2", saldo_ars=D("100000"))

    for mes in range(6, 12):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, mes, 5), MILLON, "Sueldo")
        _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, date(2026, mes, 10), D("300000"), "Supermercado")
    _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, date(2026, 11, 30), D("10000"), "Supermercado")
    db.commit()

    res = calcular_fin_de_mes(db, u, hoy=hoy)

    assert res.estado == "completo"
    assert res.ingreso_esperado == MILLON
    assert res.ingreso_posible == MILLON
    tarjeta = textos_tarjeta(res)
    assert tarjeta is not None
    assert all("Suele entrarte algo más" not in nota for nota in tarjeta["filas"][0]["notas"])
    assert "Suele entrarte algo más" not in mensaje_wpp(res)


def test_a_solo_cobros_sin_fecha_ve_tarjeta_y_permitirse_no_cambia(db, monkeypatch):  # noqa: F811
    """Quien no tiene ingreso habitual pero sí techo y >= 3 ciclos ve la tarjeta; permitirse contesta igual."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)

    # Usuario con cobros irregulares recientes (sin ingreso habitual, con techo > 0) y 3 ciclos cerrados
    u_sin_fecha, cta_sf, _ = _armar_usuario(db, "A3A", saldo_ars=D("200000"))
    # Usuario idéntico sin ningún ingreso (estado sin_ingreso) para comprobar paridad de permitirse
    u_sin_ing, cta_si, _ = _armar_usuario(db, "A3B", saldo_ars=D("200000"))

    gastos_base = (
        (date(2026, 9, 1), D("100000")),
        (date(2026, 10, 10), D("100000")),
        (date(2026, 11, 10), D("100000")),
        (date(2026, 12, 9), D("10000")),
    )
    for f, m in gastos_base:
        _agregar_tx(db, u_sin_fecha, cta_sf, TipoTransaccion.EGRESO, f, m, "Supermercado")
        _agregar_tx(db, u_sin_ing, cta_si, TipoTransaccion.EGRESO, f, m, "Supermercado")

    # Solo cobros recientes y dispares: sin ingreso habitual (tampoco temprano), pero con techo > 0
    _agregar_tx(db, u_sin_fecha, cta_sf, TipoTransaccion.INGRESO, date(2026, 11, 15), D("200000"), "Freelance y changas")
    _agregar_tx(db, u_sin_fecha, cta_sf, TipoTransaccion.INGRESO, date(2026, 11, 25), D("100000"), "Freelance y changas")
    _agregar_tx(db, u_sin_fecha, cta_sf, TipoTransaccion.INGRESO, date(2026, 12, 5), D("50000"), "Freelance y changas")
    db.commit()

    res_sf = calcular_fin_de_mes(db, u_sin_fecha, hoy=hoy)
    res_si = calcular_fin_de_mes(db, u_sin_ing, hoy=hoy)

    assert res_sf.estado == "completo"
    assert res_sf.ingreso_sin_fecha is True
    assert res_sf.ingreso_esperado == D("0")
    assert res_sf.ingreso_posible > D("0")
    assert textos_tarjeta(res_sf) is not None
    assert res_si.estado == "sin_ingreso"

    datos_sf = recolectar(db, u_sin_fecha, hoy=hoy)
    assert datos_sf.estado_fdm == "sin_ingreso"
    assert datos_sf.finales == ()
    assert datos_sf.ingreso is None

    for modo in ("contado", "cuotas"):
        cuotas = 6 if modo == "cuotas" else 1
        resp_sf = calcular_puede_permitirse(
            u_sin_fecha.id, D("150000"), modo, cantidad_cuotas=cuotas, db=db, hoy=hoy
        )
        resp_si = calcular_puede_permitirse(
            u_sin_ing.id, D("150000"), modo, cantidad_cuotas=cuotas, db=db, hoy=hoy
        )
        assert resp_sf == resp_si

    # Con menos de 3 ciclos cerrados sigue en sin_ingreso
    u_pocos, cta_p, _ = _armar_usuario(db, "A3C", saldo_ars=D("200000"))
    _agregar_tx(db, u_pocos, cta_p, TipoTransaccion.EGRESO, date(2026, 10, 1), D("50000"), "Supermercado")
    _agregar_tx(db, u_pocos, cta_p, TipoTransaccion.EGRESO, date(2026, 11, 10), D("50000"), "Supermercado")
    _agregar_tx(db, u_pocos, cta_p, TipoTransaccion.INGRESO, date(2026, 11, 20), D("150000"), "Freelance y changas")
    _agregar_tx(db, u_pocos, cta_p, TipoTransaccion.EGRESO, date(2026, 12, 9), D("10000"), "Supermercado")
    db.commit()

    res_pocos = calcular_fin_de_mes(db, u_pocos, hoy=hoy)
    assert res_pocos.estado == "sin_ingreso"
    assert res_pocos.ingreso_sin_fecha is False


# ==============================================================================
# B. COBROS EN DÓLARES Y SUELDO EN PESOS COBRADO UN MES EN DÓLARES (8.26 b)
# ==============================================================================


def test_b_cobra_en_dolares_espera_dolares_y_cero_pesos(db, monkeypatch):  # noqa: F811
    """Cobra US$1.000 el 5: el 2/12 espera US$1.000 y 0 pesos."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    u, _, cta_usd = _armar_usuario(db, "B1", saldo_usd=D("0"))

    for mes in range(5, 12):
        _agregar_tx(
            db, u, cta_usd, TipoTransaccion.INGRESO, date(2026, mes, 5), D("1000"), "Sueldo", moneda=Moneda.USD
        )
    db.commit()

    res_usd = obtener_ingreso_habitual(db, u, hoy=hoy, moneda="USD")
    res_ars = obtener_ingreso_habitual(db, u, hoy=hoy, moneda="ARS")

    pend_usd = cobros_pendientes(db, u, res_usd, hoy, date(2026, 12, 31), moneda="USD")
    pend_ars = cobros_pendientes(db, u, res_ars, hoy, date(2026, 12, 31), moneda="ARS")

    assert len(pend_usd) == 1
    assert pend_usd[0].fecha == date(2026, 12, 5)
    assert pend_usd[0].monto == D("1000")
    assert pend_ars == []


def test_b_sueldo_en_pesos_cobrado_un_mes_en_dolares(db, monkeypatch):  # noqa: F811
    """8.26 b: sueldo habitual en pesos cobrado ese mes en dólares se da por cobrado."""
    hoy = date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy)
    u, cta_ars, cta_usd = _armar_usuario(db, "B2", saldo_ars=D("0"), saldo_usd=D("0"))

    for mes in range(5, 12):
        _agregar_tx(db, u, cta_ars, TipoTransaccion.INGRESO, date(2026, mes, 5), MILLON, "Sueldo")
    db.commit()

    # Sin ingresos en dólares no debe consultar la cotización
    llamadas_cot: list[object] = []
    real_cot = cobros_esperados_service.obtener_cotizaciones_por_fechas

    def spy_cot(*args, **kwargs):
        llamadas_cot.append((args, kwargs))
        return real_cot(*args, **kwargs)

    monkeypatch.setattr(cobros_esperados_service, "obtener_cotizaciones_por_fechas", spy_cot)
    res_ars = obtener_ingreso_habitual(db, u, hoy=hoy, moneda="ARS")
    pend_sin_usd = cobros_pendientes(db, u, res_ars, hoy, date(2026, 12, 31), moneda="ARS")
    assert len(pend_sin_usd) == 1
    assert pend_sin_usd[0].monto == MILLON
    assert llamadas_cot == []

    # Ahora cobra el sueldo de diciembre en dólares (US$1.000 x $1.000 = $1.000.000 >= 70%)
    _agregar_tx(
        db, u, cta_usd, TipoTransaccion.INGRESO, date(2026, 12, 4), D("1000"), "Sueldo", moneda=Moneda.USD
    )
    db.commit()

    pend_con_usd = cobros_pendientes(db, u, res_ars, hoy, date(2026, 12, 31), moneda="ARS")
    assert pend_con_usd == []
    assert len(llamadas_cot) == 1

    # Sin cotización de ese día ni anterior, no tapa nada
    db.query(CotizacionDolar).delete()
    db.commit()
    pend_sin_cot = cobros_pendientes(db, u, res_ars, hoy, date(2026, 12, 31), moneda="ARS")
    assert len(pend_sin_cot) == 1
    assert pend_sin_cot[0].monto == MILLON


# ==============================================================================
# C. AVISO "TE FALTAN" DÍA POR DÍA (DECISIÓN 1 / CAMBIO DE 6A)
# ==============================================================================


def test_c_faltante_por_fechas_casos_y_vencido():
    """Los seis casos de C de sueldos_s1.md y el vencimiento anterior a hoy."""
    hoy = date(2026, 12, 10)

    # 1. Saldo 100.000, vence 150.000 el 25, cobra 1.000.000 el 20 -> None
    assert (
        faltante_por_fechas(
            D("100000"),
            [(date(2026, 12, 25), D("150000"))],
            [(date(2026, 12, 20), MILLON)],
            hoy,
        )
        is None
    )
    # 2. Saldo 200.000, vence 400.000 el 28, cobra 500.000 el 20 -> None
    assert (
        faltante_por_fechas(
            D("200000"),
            [(date(2026, 12, 28), D("400000"))],
            [(date(2026, 12, 20), D("500000"))],
            hoy,
        )
        is None
    )
    # 3. Saldo 200.000, vence 400.000 el 15, cobra 500.000 el 20 -> (200.000, 15/12)
    assert faltante_por_fechas(
        D("200000"),
        [(date(2026, 12, 15), D("400000"))],
        [(date(2026, 12, 20), D("500000"))],
        hoy,
    ) == (D("200000"), date(2026, 12, 15))
    # 4. Saldo 200.000, vence 400.000 el 28, cobro atrasado del 5 -> (200.000, 28/12)
    assert faltante_por_fechas(
        D("200000"),
        [(date(2026, 12, 28), D("400000"))],
        [(date(2026, 12, 5), D("500000"))],
        hoy,
    ) == (D("200000"), date(2026, 12, 28))
    # 5. Saldo 0, vence 400.000 el 20, cobra 500.000 el 20 -> None
    assert (
        faltante_por_fechas(
            D("0"),
            [(date(2026, 12, 20), D("400000"))],
            [(date(2026, 12, 20), D("500000"))],
            hoy,
        )
        is None
    )
    # 6. Saldo 100.000, vence 150.000 el 12 y 700.000 el 28, cobra 500.000 el 20 -> (250.000, 28/12)
    assert faltante_por_fechas(
        D("100000"),
        [(date(2026, 12, 12), D("150000")), (date(2026, 12, 28), D("700000"))],
        [(date(2026, 12, 20), D("500000"))],
        hoy,
    ) == (D("250000"), date(2026, 12, 28))

    # Vencido hace 3 días (7/12) y cobro de mañana (11/12) -> avisa con el día de hoy (10/12)
    assert faltante_por_fechas(
        D("100000"),
        [(date(2026, 12, 7), D("150000"))],
        [(date(2026, 12, 11), D("500000"))],
        hoy,
    ) == (D("50000"), hoy)

    r_vencido = SimpleNamespace(
        hoy=hoy,
        inicio_ciclo=date(2026, 12, 1),
        fin_ciclo=date(2026, 12, 31),
        libre_ars=D("-50000"),
        libre_usd=D("0"),
        datos_viejos=False,
        compromisos_ars=[{"id": "f1", "monto": D("150000"), "fecha_cobro": "2026-12-07"}],
        compromisos_usd=[],
        cobros_ars=((date(2026, 12, 11), D("500000")),),
        cobros_usd=(),
    )
    assert avisos_que_corresponden(r_vencido, ("ARS",), frozenset({"ARS"})) == [
        ("ARS", D("50000"), "Ojo: el 10/12 te faltarían $50.000 para cubrir lo que vence.")
    ]


def test_c_texto_exacto_y_largo_montos_grandes():
    """Texto exacto en pesos y dólares y tope de 90 caracteres con montos muy grandes."""
    t_ars = texto_aviso_fin_de_mes(D("50000"), "ARS", date(2026, 12, 25))
    assert t_ars == "Ojo: el 25/12 te faltarían $50.000 para cubrir lo que vence."

    t_usd = texto_aviso_fin_de_mes(D("50"), "USD", date(2026, 12, 25))
    assert t_usd == "Ojo: el 25/12 te faltarían US$50 para cubrir lo que vence en dólares."

    t_dia_chico = texto_aviso_fin_de_mes(D("50000"), "ARS", date(2026, 12, 5))
    assert t_dia_chico == "Ojo: el 5/12 te faltarían $50.000 para cubrir lo que vence."

    t_grande_ars = texto_aviso_fin_de_mes(D("999999999999"), "ARS", date(2026, 12, 25))
    assert t_grande_ars == "Ojo: el 25/12 te faltarían $999.999.999.999 para cubrir lo que vence."

    t_grande_usd = texto_aviso_fin_de_mes(D("999999999999"), "USD", date(2026, 12, 25))
    assert (
        t_grande_usd
        == "Ojo: el 25/12 te faltarían US$999.999.999.999 para cubrir lo que vence en dólares."
    )

    for txt in (t_ars, t_usd, t_dia_chico, t_grande_ars, t_grande_usd):
        assert len(txt) <= 90
        assert "\n" not in txt
        assert problemas_texto_web(txt) == []
        assert problemas_texto_wpp(txt) == []


def test_c_dolares_con_cobro_antes_y_despues(db, monkeypatch):  # noqa: F811
    """En dólares, cobro el 20 cubre factura del 25 y no cubre la del 15."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)
    u, cta_ars, cta_usd = _armar_usuario(db, "C_USD", saldo_ars=D("100000"), saldo_usd=D("200"))

    for mes in range(5, 12):
        _agregar_tx(
            db,
            u,
            cta_usd,
            TipoTransaccion.INGRESO,
            date(2026, mes, 20),
            D("1000"),
            "Sueldo",
            moneda=Moneda.USD,
            fecha_creacion=datetime(2026, mes, 20, 12, 0, tzinfo=TZ_ARGENTINA),
        )
    _agregar_tx(
        db,
        u,
        cta_ars,
        TipoTransaccion.EGRESO,
        hoy,
        D("1000"),
        "Supermercado",
        fecha_creacion=datetime(2026, 12, 10, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    fact_usd = Factura(
        usuario_id=u.id,
        descripcion="Servidor",
        monto=D("400"),
        moneda=Moneda.USD,
        fecha_vencimiento=date(2026, 12, 25),
        estado="pendiente",
        origen="whatsapp_pdf",
    )
    db.add(fact_usd)
    db.commit()

    # Cobro el 20, factura el 25 -> no avisa
    res_antes = calcular_fin_de_mes(db, u, hoy=hoy)
    assert res_antes.libre_usd == D("-200")
    assert res_antes.cobros_usd == ((date(2026, 12, 20), D("1000")),)
    assert avisos_que_corresponden(res_antes, ("ARS", "USD"), frozenset({"ARS", "USD"})) == []

    # Misma factura el 15 -> avisa en dólares
    fact_usd.fecha_vencimiento = date(2026, 12, 15)
    db.commit()

    res_despues = calcular_fin_de_mes(db, u, hoy=hoy)
    assert res_despues.libre_usd == D("-200")
    assert res_despues.cobros_usd == ((date(2026, 12, 20), D("1000")),)
    assert avisos_que_corresponden(res_despues, ("ARS", "USD"), frozenset({"ARS", "USD"})) == [
        ("USD", D("200"), "Ojo: el 15/12 te faltarían US$200 para cubrir lo que vence en dólares.")
    ]


def test_c_dolares_pesificados_no_se_avisan_dos_veces():
    """La parte en dólares que se paga con pesos se avisa solo en pesos y se resta en dólares."""
    hoy = date(2026, 12, 10)

    # Solo resumen USD pesificado en parte (100 cubiertos con USD, 200 pesificados en ARS)
    r_solo_pesificado = SimpleNamespace(
        hoy=hoy,
        inicio_ciclo=date(2026, 12, 1),
        fin_ciclo=date(2026, 12, 31),
        libre_ars=D("-210000"),
        libre_usd=D("0"),
        datos_viejos=False,
        compromisos_ars=[
            {
                "id": "tarj-1-usd-pesificado",
                "tipo": "dolares_con_pesos",
                "monto": D("260000"),
                "fecha_cobro": "2026-12-15",
                "monto_usd": 200,
            }
        ],
        compromisos_usd=[
            {
                "id": "tarj-1-usd",
                "tipo": "resumen_tarjeta",
                "monto": D("300"),
                "fecha_cobro": "2026-12-15",
            }
        ],
        cobros_ars=(),
        cobros_usd=(),
    )
    assert avisos_que_corresponden(
        r_solo_pesificado, ("ARS", "USD"), frozenset({"ARS", "USD"})
    ) == [("ARS", D("210000"), "Ojo: el 15/12 te faltarían $210.000 para cubrir lo que vence.")]

    # Factura USD de 80 el 12/12 + resumen USD de 300 el 25/12 pesificado entero + cobro USD de 100 el 20/12
    r_mixto = SimpleNamespace(
        hoy=hoy,
        inicio_ciclo=date(2026, 12, 1),
        fin_ciclo=date(2026, 12, 31),
        libre_ars=D("-390000"),
        libre_usd=D("-80"),
        datos_viejos=False,
        compromisos_ars=[
            {
                "id": "tarj-1-usd-pesificado",
                "tipo": "dolares_con_pesos",
                "monto": D("390000"),
                "fecha_cobro": "2026-12-25",
                "monto_usd": 300,
            }
        ],
        compromisos_usd=[
            {
                "id": "fact-usd",
                "tipo": "factura",
                "monto": D("80"),
                "fecha_cobro": "2026-12-12",
            },
            {
                "id": "tarj-1-usd",
                "tipo": "resumen_tarjeta",
                "monto": D("300"),
                "fecha_cobro": "2026-12-25",
            },
        ],
        cobros_ars=(),
        cobros_usd=((date(2026, 12, 20), D("100")),),
    )
    assert avisos_que_corresponden(r_mixto, ("ARS", "USD"), frozenset({"ARS", "USD"})) == [
        ("ARS", D("390000"), "Ojo: el 25/12 te faltarían $390.000 para cubrir lo que vence."),
        ("USD", D("80"), "Ojo: el 12/12 te faltarían US$80 para cubrir lo que vence en dólares."),
    ]


def test_c_db_sueldo_y_factura_campanita_y_whatsapp(db, monkeypatch):  # noqa: F811
    """Sueldo el 20: factura el 25 no avisa en ningún canal; el 15 avisa en ambos con igual texto."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)
    u, cta, _ = _armar_usuario(db, "C_DB1", saldo_ars=D("100000"))
    u.telefono = "+5491155550001"
    u.telefono_normalizado = "+5491155550001"

    for mes in range(5, 12):
        _agregar_tx(
            db,
            u,
            cta,
            TipoTransaccion.INGRESO,
            date(2026, mes, 20),
            MILLON,
            "Sueldo",
            fecha_creacion=datetime(2026, mes, 20, 12, 0, tzinfo=TZ_ARGENTINA),
        )
    _agregar_tx(
        db,
        u,
        cta,
        TipoTransaccion.EGRESO,
        hoy,
        D("1000"),
        "Supermercado",
        fecha_creacion=datetime(2026, 12, 10, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    factura = Factura(
        usuario_id=u.id,
        descripcion="Alquiler",
        monto=D("150000"),
        moneda=Moneda.ARS,
        fecha_vencimiento=date(2026, 12, 25),
        estado="pendiente",
        origen="whatsapp_pdf",
    )
    db.add(factura)
    db.commit()

    mock_enviar = MagicMock(return_value=True)
    monkeypatch.setattr(whatsapp_service, "_enviar_registrado", mock_enviar)

    # Factura el 25 (después del sueldo del 20) -> ni campanita ni WhatsApp
    res_25 = calcular_fin_de_mes(db, u, hoy=hoy)
    assert res_25.libre_ars == D("-50000")
    assert res_25.cobros_ars == ((date(2026, 12, 20), MILLON),)
    assert avisar_fin_de_mes(db, u, hoy=hoy) == 0
    assert (
        db.query(Notificacion)
        .filter(
            Notificacion.usuario_id == u.id,
            Notificacion.tipo == TipoNotificacion.PROYECCION_NEGATIVA,
        )
        .count()
        == 0
    )
    with buzon_de_respuesta(u.telefono):
        enviar_whatsapp(u.telefono, "Listo.")
        assert agregar_aviso_fin_de_mes(db, u, hoy=hoy) is False
    assert mock_enviar.call_count == 1
    assert mock_enviar.call_args[1].get("texto") == "Listo."

    # Misma factura el 15 (antes del sueldo del 20) -> campanita y WhatsApp con el mismo texto
    factura.fecha_vencimiento = date(2026, 12, 15)
    db.commit()

    assert avisar_fin_de_mes(db, u, hoy=hoy) == 1
    notif = (
        db.query(Notificacion)
        .filter(
            Notificacion.usuario_id == u.id,
            Notificacion.tipo == TipoNotificacion.PROYECCION_NEGATIVA,
        )
        .one()
    )
    texto_esperado = "Ojo: el 15/12 te faltarían $50.000 para cubrir lo que vence."
    assert notif.mensaje == texto_esperado
    assert notif.datos_template == {
        "moneda": "ARS",
        "inicio_ciclo": "2026-12-01",
        "fin_ciclo": "2026-12-31",
        "faltante": "50000",
        "dia": "2026-12-15",
    }
    assert problemas_texto_web(notif.mensaje) == []

    mock_enviar.reset_mock()
    with buzon_de_respuesta(u.telefono):
        enviar_whatsapp(u.telefono, "Listo.")
        assert agregar_aviso_fin_de_mes(db, u, hoy=hoy) is True
    assert mock_enviar.call_count == 1
    saliente = mock_enviar.call_args[1].get("texto")
    assert saliente == f"Listo.\n{texto_esperado}"
    assert saliente.split("\n", 1)[1] == notif.mensaje
    assert problemas_texto_wpp(saliente) == []


def test_c_db_ingreso_posible_alto_sin_cobros_esperados_avisa_igual(db, monkeypatch):  # noqa: F811
    """El techo (ingreso_posible) nunca cuenta para el aviso: sin cobros esperados avisa igual."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)
    u, cta, _ = _armar_usuario(db, "C_DB2", saldo_ars=D("100000"))

    _agregar_tx(
        db,
        u,
        cta,
        TipoTransaccion.INGRESO,
        date(2026, 11, 15),
        D("500000"),
        "Freelance y changas",
        fecha_creacion=datetime(2026, 11, 15, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    _agregar_tx(
        db,
        u,
        cta,
        TipoTransaccion.INGRESO,
        date(2026, 11, 25),
        D("250000"),
        "Freelance y changas",
        fecha_creacion=datetime(2026, 11, 25, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    _agregar_tx(
        db,
        u,
        cta,
        TipoTransaccion.INGRESO,
        date(2026, 12, 5),
        D("100000"),
        "Freelance y changas",
        fecha_creacion=datetime(2026, 12, 5, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    _agregar_tx(
        db,
        u,
        cta,
        TipoTransaccion.EGRESO,
        hoy,
        D("1000"),
        "Supermercado",
        fecha_creacion=datetime(2026, 12, 10, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(
        Factura(
            usuario_id=u.id,
            descripcion="Alquiler",
            monto=D("150000"),
            moneda=Moneda.ARS,
            fecha_vencimiento=date(2026, 12, 25),
            estado="pendiente",
            origen="whatsapp_pdf",
        )
    )
    db.commit()

    res = calcular_fin_de_mes(db, u, hoy=hoy)
    assert res.ingreso_esperado == D("0")
    assert res.ingreso_posible > D("150000")
    assert res.cobros_ars == ()
    assert res.libre_ars == D("-50000")

    assert avisar_fin_de_mes(db, u, hoy=hoy) == 1
    notif = (
        db.query(Notificacion)
        .filter(
            Notificacion.usuario_id == u.id,
            Notificacion.tipo == TipoNotificacion.PROYECCION_NEGATIVA,
        )
        .one()
    )
    assert notif.mensaje == "Ojo: el 25/12 te faltarían $50.000 para cubrir lo que vence."
    assert notif.datos_template["dia"] == "2026-12-25"


# ==============================================================================
# D. ACTUALIZAR SALDO (8.26 a y g) POR FIN DE MES / COBROS PENDIENTES
# ==============================================================================


@pytest.mark.parametrize(
    ("hoy", "fecha_ajuste", "monto_ajuste", "changas", "esperado"),
    [
        (date(2026, 12, 4), date(2026, 12, 4), D("1000000"), None, D("0")),
        (date(2026, 12, 2), date(2026, 12, 2), D("500000"), None, MILLON),
        (date(2026, 12, 7), date(2026, 12, 7), D("350000"), D("200000"), D("0")),
        (date(2026, 12, 7), date(2026, 12, 7), D("350000"), None, MILLON),
    ],
)
def test_d_actualizar_saldo_tapa_o_no_el_sueldo(
    db, monkeypatch, hoy, fecha_ajuste, monto_ajuste, changas, esperado  # noqa: F811
):
    """Casos de 8.26 a y g probados a través de calcular_fin_de_mes."""
    fijar_hoy(monkeypatch, hoy)
    u, cta, _ = _armar_usuario(db, f"D_{hoy.day}_{int(monto_ajuste)}")

    for mes in range(5, 12):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, mes, 5), MILLON, "Sueldo")
    if changas is not None:
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, hoy, changas, "Freelance y changas")
    db.add(
        AjusteSaldo(
            billetera_id=cta.id,
            monto=monto_ajuste,
            absorbido=D("0"),
            saldo_anterior=D("0"),
            saldo_declarado=monto_ajuste,
            fecha=fecha_ajuste,
        )
    )
    db.commit()

    res = calcular_fin_de_mes(db, u, hoy=hoy)
    assert res.ingreso_esperado == esperado


# ==============================================================================
# E. DOS FACTURAS DE LA MISMA SUBCATEGORÍA (8.26 c)
# ==============================================================================


def test_e_dos_facturas_misma_subcategoria_empareja_por_monto(db, monkeypatch):  # noqa: F811
    """Dos facturas de Luz (30.000 y 90.000) pagadas el mes pasado por 30.000 y 90.000 descuentan 120.000."""
    hoy = date(2026, 12, 15)
    fijar_hoy(monkeypatch, hoy)
    u, cta, _ = _armar_usuario(db, "E1")
    cat_id, sub_id = _cat_y_sub(db, "egreso", "Luz", "Vivienda")

    # Dos facturas del mismo rubro que vencen en diciembre
    db.add_all([
        Factura(
            usuario_id=u.id,
            descripcion="Luz depto A",
            monto=D("30000"),
            moneda=Moneda.ARS,
            fecha_vencimiento=date(2026, 12, 20),
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            estado="pendiente",
            origen="whatsapp_pdf",
        ),
        Factura(
            usuario_id=u.id,
            descripcion="Luz depto B",
            monto=D("90000"),
            moneda=Moneda.ARS,
            fecha_vencimiento=date(2026, 12, 22),
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            estado="pendiente",
            origen="whatsapp_pdf",
        ),
    ])

    # Mes pasado (noviembre): 30.000 y 90.000 de Luz + 50.000 de Supermercado
    _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, date(2026, 11, 1), D("50000"), "Supermercado")
    _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, date(2026, 11, 10), D("30000"), "Luz", "Vivienda")
    _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, date(2026, 11, 12), D("90000"), "Luz", "Vivienda")
    db.commit()

    res = gasto_cotidiano(db, u, date(2026, 12, 1), date(2026, 12, 31), hoy)

    assert len(res.ciclos) == 1
    assert res.ciclos[0][0] == D("170000")
    assert res.sin_facturas[0][0] == D("50000")


# ==============================================================================
# F. PRÓXIMOS PAGOS OCULTA RESTOS INSIGNIFICANTES (8.26 d)
# ==============================================================================


def test_f_proximos_pagos_filtra_restos_menores_a_uno_o_un_centavo(db, monkeypatch):  # noqa: F811
    """Oculta $0,40 en pesos y US$0,005 en dólares sin tocar las facturas ni la deuda."""
    hoy = date(2026, 12, 14)
    fijar_hoy(monkeypatch, hoy)
    u, _, _ = _armar_usuario(db, "F1")

    factura_chica = Factura(
        usuario_id=u.id,
        descripcion="Resto pesos",
        monto=D("0.40"),
        moneda=Moneda.ARS,
        fecha_vencimiento=date(2026, 12, 20),
        estado="pendiente",
        origen="whatsapp_pdf",
    )
    factura_ok_ars = Factura(
        usuario_id=u.id,
        descripcion="Factura pesos",
        monto=D("1.00"),
        moneda=Moneda.ARS,
        fecha_vencimiento=date(2026, 12, 21),
        estado="pendiente",
        origen="whatsapp_pdf",
    )
    factura_ok_usd = Factura(
        usuario_id=u.id,
        descripcion="Factura dolares",
        monto=D("0.01"),
        moneda=Moneda.USD,
        fecha_vencimiento=date(2026, 12, 22),
        estado="pendiente",
        origen="whatsapp_pdf",
    )
    db.add_all([factura_chica, factura_ok_ars, factura_ok_usd])
    db.commit()

    # Resto sub-centavo en USD (US$0,005) devuelto como ítem de deuda en el ciclo
    real_pagos_deudas = pagos_proximos_service.pagos_de_deudas

    def _pagos_con_resto_usd(*args, **kwargs):
        items = real_pagos_deudas(*args, **kwargs)
        items.append({
            "id": "resto-usd-chico",
            "nombre": "Resto dolares",
            "monto": 0.005,
            "moneda": "USD",
            "fecha_cobro": "2026-12-23",
            "dias_restantes": 9,
            "tipo": "deuda",
            "color": None,
            "red": None,
            "billetera_nombre": None,
            "billetera_id": None,
            "es_vencido": False,
            "factura_id": None,
            "estado_factura": None,
        })
        return items

    monkeypatch.setattr(pagos_proximos_service, "pagos_de_deudas", _pagos_con_resto_usd)

    lista = listar_pagos_proximos(db, u, date(2026, 12, 31), hoy=hoy)
    nombres = [item["nombre"] for item in lista]

    assert not any("Resto pesos" in nombre for nombre in nombres)
    assert "Resto dolares" not in nombres
    assert "Factura de Factura pesos" in nombres
    assert "Factura de Factura dolares" in nombres

    # La factura chica sigue intacta en la base
    db.refresh(factura_chica)
    assert factura_chica.estado == "pendiente"
    assert factura_chica.monto == D("0.40")


# ==============================================================================
# G. INGRESO HABITUAL CON lo_que_suele_cobrar (PERSONAS 17, 62, 56 Y 15)
# ==============================================================================


@pytest.mark.parametrize(
    ("codigo", "esperado_mil", "tipo_esperado"),
    [
        ("17", D("1350000"), "regular"),
        ("62", D("1000000"), "regular"),
        ("56", D("2719000"), "regular"),
        ("15", D("718000"), "variable"),
    ],
)
def test_g_ingreso_habitual_personas_de_prueba(db, monkeypatch, codigo, esperado_mil, tipo_esperado):  # noqa: F811
    """Verifica el monto habitual al 31/12/2026 en las personas 17, 62, 56 y 15."""
    hoy = date(2026, 12, 31)
    fijar_hoy(monkeypatch, hoy)

    todas = {**P(), **P3()[0]}
    clave = next(k for k in todas if k.startswith(codigo))
    tipo_c, valor_c, cobros = todas[clave]
    u, cta, _ = _armar_usuario(db, f"G_{codigo}", ciclo_tipo=tipo_c, ciclo_valor=valor_c)

    for item in cobros:
        fecha_tx, monto_tx, sub_nom = item[0], item[1], item[2]
        if fecha_tx <= hoy:
            _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, fecha_tx, monto_tx, sub_nom)
    db.commit()

    res = obtener_ingreso_habitual(db, u, hoy=hoy, moneda="ARS")

    assert res.tipo == tipo_esperado
    assert res.monto is not None
    if codigo in ("17", "62"):
        assert res.monto == esperado_mil
    else:
        assert redondear_mil(res.monto) == esperado_mil


# ==============================================================================
# H. AGUINALDO DE ENERO -> 18/12 (I4)
# ==============================================================================


def test_h_aguinaldo_de_enero_proxima_fecha_18_dic(db, monkeypatch):  # noqa: F811
    """Un aguinaldo cobrado el 5/1 es el de diciembre anterior: el próximo se espera el 18/12."""
    hoy = date(2027, 12, 8)
    fijar_hoy(monkeypatch, hoy)
    fechas_ag = [date(2026, 6, 30), date(2027, 1, 5), date(2027, 6, 30)]

    assert proxima_fecha_aguinaldo(fechas_ag, hoy) == date(2027, 12, 18)

    # También a través de obtener_ingreso_habitual
    u, cta, _ = _armar_usuario(db, "H1")
    for mes in range(6, 12):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2027, mes, 5), MILLON, "Sueldo")
    for f_ag in fechas_ag:
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, f_ag, D("500000"), "Aguinaldo")
    db.commit()

    res = obtener_ingreso_habitual(db, u, hoy=hoy, moneda="ARS")
    assert res.tiene_aguinaldo is True
    assert res.proximo_aguinaldo_fecha == date(2027, 12, 18)


# ==============================================================================
# I. ADELANTO DE SUELDO Y PRÓXIMO COBRO (D-D)
# ==============================================================================


def test_i_proximo_cobro_adelanto_y_falta_plata(db, monkeypatch):  # noqa: F811
    """Mes desde el 1, cobra el 5, adelanto el 10/12/2026 -> 5/1/2027; sin historial -> 1/1/2027."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)

    u, cta, _ = _armar_usuario(db, "I1")
    for mes in range(5, 13):
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, mes, 5), MILLON, "Sueldo")
        # Segunda fuente menor el 20: no debe desplazar a la fuente mayor
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, date(2026, mes, 20), D("200000"), "Alquileres")
    db.commit()

    assert proximo_cobro(db, u, hoy) == date(2027, 1, 5)
    adelanto = crear_adelanto(
        db, u, nombre="Galicia", monto=D("200000"), billetera_id=cta.id, fecha=hoy, hoy=hoy
    )
    assert adelanto.fecha_primer_vencimiento == date(2027, 1, 5)
    comparacion = me_falta_plata(db, u, D("100000"), plazo=0, hoy=hoy)
    assert comparacion.hasta == date(2027, 1, 5)

    # Sin historial: vuelve al comienzo del mes siguiente
    u_sin, cta_sin, _ = _armar_usuario(db, "I2")
    assert proximo_cobro(db, u_sin, hoy) == date(2027, 1, 1)
    adelanto_sin = crear_adelanto(
        db, u_sin, nombre="Galicia", monto=D("200000"), billetera_id=cta_sin.id, fecha=hoy, hoy=hoy
    )
    assert adelanto_sin.fecha_primer_vencimiento == date(2027, 1, 1)


# ==============================================================================
# J. SOBRANTE A PRECIOS DE HOY EN "¿ME LO PUEDO PERMITIR?" (8.25 c)
# ==============================================================================


def test_j_sobrante_a_precios_de_hoy_con_ipc(db, monkeypatch):  # noqa: F811
    """Con inflación mensual constante y ahorro real de 600.000, sobrante da 600.000 (sin IPC: 591.177)."""
    hoy = date(2026, 12, 14)
    fijar_hoy(monkeypatch, hoy)
    u, cta, cta_usd = _armar_usuario(db, "J1", saldo_ars=D("500000"), saldo_usd=D("0"))
    u.is_admin = False

    # Tres meses cerrados con inflación de 1,5% mensual y ahorro real constante de $600.000
    datos_meses = (
        (date(2026, 9, 5), D("970661.75"), date(2026, 9, 15), D("388264.70")),
        (date(2026, 10, 5), D("985221.67"), date(2026, 10, 15), D("394088.67")),
        (date(2026, 11, 5), D("1000000.00"), date(2026, 11, 15), D("400000.00")),
    )
    for f_ing, m_ing, f_gas, m_gas in datos_meses:
        _agregar_tx(db, u, cta, TipoTransaccion.INGRESO, f_ing, m_ing, "Sueldo")
        _agregar_tx(db, u, cta, TipoTransaccion.EGRESO, f_gas, m_gas, "Supermercado")
    db.commit()

    # Sin IPC cargado: los montos quedan nominales (~591.177)
    datos_sin_ipc = recolectar(db, u, hoy=hoy)
    assert datos_sin_ipc.sobrante == D("591176.68")

    # Con índices IPC: cada mes cerrado pasa a precios de hoy -> 600.000 exactos
    for mes_str, indice in (
        ("2026-09", D("100.0000")),
        ("2026-10", D("101.5000")),
        ("2026-11", D("103.0225")),
        ("2026-12", D("103.0225")),
    ):
        db.add(IPCCache(fecha_dato=mes_str, indice_acumulado=indice))
    db.commit()

    datos_con_ipc = recolectar(db, u, hoy=hoy)
    assert datos_con_ipc.sobrante == D("600000.00")

    # Los movimientos en dólares también se llevan a precios de hoy con su fecha
    _agregar_tx(
        db, u, cta_usd, TipoTransaccion.INGRESO, date(2026, 9, 10), D("1000"), "Sueldo", moneda=Moneda.USD
    )
    db.commit()
    movs_usd = movimientos_dolares_en_pesos(
        db,
        u,
        [(date(2026, 9, 1), date(2026, 9, 30))],
        hoy,
        D("1000"),
        ipc={"2026-09": D("100"), "2026-12": D("120")},
    )
    assert movs_usd == [(D("1200000.00"), D("0.00"), 1)]


# ------------------------------------------------------------------------------
# Correcciones de las pruebas: el techo no cuenta lo que ya entró, meses raros y pocos meses
# ------------------------------------------------------------------------------

def _sueldo_dia_5(db, monkeypatch, hoy: date):  # noqa: F811
    """$1.000.000 cada día 5 de junio a noviembre de 2026; diciembre todavía sin cargar."""
    fijar_hoy(monkeypatch, date(2026, 12, 4))
    p = Persona(db).cobra(*[(date(2026, mes, 5), MILLON) for mes in range(6, 12)])
    registrar_control(db, p.u.id, p.cuenta.id, D("200000"))
    fijar_hoy(monkeypatch, hoy)
    return p


def test_techo_no_cuenta_el_sueldo_que_entro_por_actualizar_saldo(db, monkeypatch):  # noqa: F811
    p = _sueldo_dia_5(db, monkeypatch, date(2026, 12, 6))
    assert p.fin_de_mes(date(2026, 12, 6)).ingreso_posible == MILLON
    registrar_control(db, p.u.id, p.cuenta.id, D("1200000"))
    for dia in range(6, 32):
        r = p.fin_de_mes(date(2026, 12, dia))
        assert (r.ingreso_esperado, r.ingreso_posible) == (0, 0), dia


def test_techo_no_cuenta_un_ingreso_que_entro_una_sola_vez(db, monkeypatch):  # noqa: F811
    p = _sueldo_dia_5(db, monkeypatch, date(2026, 12, 6))
    _agregar_tx(
        db, p.u, p.cuenta, TipoTransaccion.INGRESO, date(2026, 12, 5), MILLON, "Cobros de personas"
    )
    db.commit()
    r = p.fin_de_mes(date(2026, 12, 6))
    assert (r.ingreso_esperado, r.ingreso_posible) == (0, 0)


@pytest.mark.parametrize("codigo", ["55", "60", "63"])
def test_mes_raro_no_se_espera_al_mes_siguiente(db, codigo):  # noqa: F811
    """Octubre con bono, sueldo anotado dos veces o un cero de más: en noviembre, ya cobrado, no falta nada."""
    anotados, _ = P3()
    nombre = next(n for n in anotados if n.startswith(codigo))
    ciclo = (anotados[nombre][0], anotados[nombre][1])
    p = Persona(db, ciclo=ciclo)
    cobros = [c for c in anotados[nombre][2] if c[0] < date(2026, 12, 1)]
    p.cobra(*[(c[0], Decimal(str(c[1]))) for c in cobros])
    for dia in range(2, 31):
        r = p.fin_de_mes(date(2026, 11, dia))
        assert r.ingreso_esperado == 0, dia


def test_pocos_meses_variables_cuenta_el_mas_bajo():
    assert lo_mas_bajo([D("1200000"), D("800000"), D("1500000")]) == D("800000.00")
    assert lo_mas_bajo([D("900000"), D("800000"), D("1500000"), D("1000000")]) == D("900000.00")


# ------------------------------------------------------------------------------
# Correcciones de la revisión del 28/12/2026
# ------------------------------------------------------------------------------

def _con_cotizacion(db):  # noqa: F811
    """Dólar oficial a $1.000 desde junio, para que tapar o no dependa solo de la regla."""
    for mes in range(6, 13):
        for dia in (1, 3, 5):
            if not db.query(CotizacionDolar).filter_by(fecha=date(2026, mes, dia), tipo="oficial").first():
                db.add(CotizacionDolar(
                    id=uuid.uuid4(), fecha=date(2026, mes, dia), tipo="oficial",
                    compra=D("1000"), venta=D("1000"), promedio=D("1000"),
                ))
    db.commit()


def test_parte_en_dolares_y_parte_en_pesos_todos_los_meses(db, monkeypatch):  # noqa: F811
    """US$500 el 3 y $500.000 el 5: anotar los dólares no da por cobrados los pesos."""
    fijar_hoy(monkeypatch, date(2026, 12, 4))
    p = Persona(db)
    _con_cotizacion(db)
    p.cobra(*[(date(2026, m, 5), D("500000")) for m in range(6, 12)])
    p.cobra(*[(date(2026, m, 3), D("500")) for m in range(6, 13)], moneda=Moneda.USD)
    assert p.esperado(date(2026, 12, 4)) == D("500000")


def test_dos_meses_seguidos_cobra_el_sueldo_en_dolares(db, monkeypatch):  # noqa: F811
    """En noviembre y diciembre los dólares vinieron en lugar de los pesos: no se esperan aparte."""
    fijar_hoy(monkeypatch, date(2026, 12, 4))
    p = Persona(db)
    _con_cotizacion(db)
    p.cobra(*[(date(2026, m, 5), MILLON) for m in range(5, 11)])
    p.cobra((date(2026, 11, 5), D("1000")), (date(2026, 12, 3), D("1000")), moneda=Moneda.USD)
    assert p.esperado(date(2026, 12, 4)) == 0


@pytest.mark.parametrize(
    "ultimos",
    [
        pytest.param([(date(2026, 12, 5), MILLON), (date(2026, 12, 5), MILLON)], id="dos_veces"),
        pytest.param([(date(2026, 12, 5), D("500000")), (date(2026, 12, 6), D("500000"))], id="mitades"),
        pytest.param([(date(2026, 12, 5), D("10000000"))], id="un_cero_de_mas"),
    ],
)
def test_numero_alto_no_promete_un_error_de_carga(db, monkeypatch, ultimos):  # noqa: F811
    p = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(6, 12)], *ultimos)
    for hoy in (date(2026, 12, 7), date(2026, 12, 20)):
        assert p.fin_de_mes(hoy).ingreso_posible == 0, hoy
    for hoy in (date(2027, 1, 2), date(2027, 1, 4)):
        assert p.fin_de_mes(hoy).ingreso_posible == MILLON, hoy


def test_aviso_cuenta_el_cobro_el_dia_mas_tarde_en_que_entro(db, monkeypatch):  # noqa: F811
    """Cobra entre el 1 y el 10: algo que vence el 8 puede quedar sin cubrir; el 10, no."""
    cobros = [(date(2026, 6 + i, d), MILLON) for i, d in enumerate((7, 3, 10, 7, 6, 10))]
    p = Persona(db).cobra(*cobros)
    r = p.fin_de_mes(date(2026, 12, 2))
    assert r.ingreso_esperado == MILLON
    ((dia, monto),) = r.cobros_ars
    assert (dia, monto) == (date(2026, 12, 10), MILLON)
    saldo = D("0")
    assert faltante_por_fechas(saldo, [(date(2026, 12, 8), D("400000"))], list(r.cobros_ars), r.hoy) == (
        D("400000"), date(2026, 12, 8),
    )
    assert faltante_por_fechas(saldo, [(date(2026, 12, 10), D("400000"))], list(r.cobros_ars), r.hoy) is None


def test_aviso_con_fecha_fija_no_corre_el_dia(db, monkeypatch):  # noqa: F811
    p = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(6, 12)])
    assert p.fin_de_mes(date(2026, 12, 2)).cobros_ars == ((date(2026, 12, 5), MILLON),)


def test_aguinaldo_solo_si_sigue_el_sueldo(db, monkeypatch):  # noqa: F811
    """Con sueldo se espera, y el aviso le da 6 días más; con solo changas, no."""
    con_sueldo = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(6, 13)])
    con_sueldo.cobra((date(2026, 6, 30), D("500000")), sub="Aguinaldo")
    r = con_sueldo.fin_de_mes(date(2026, 12, 10))
    assert r.ingreso_esperado == D("500000")
    assert r.cobros_ars == ((date(2026, 12, 24), D("500000")),)

    sin_sueldo = Persona(db).cobra(
        *[(date(2026, m, 5), D("400000")) for m in range(6, 13)], sub="Freelance y changas"
    )
    sin_sueldo.cobra((date(2026, 6, 30), D("500000")), sub="Aguinaldo")
    assert sin_sueldo.esperado(date(2026, 12, 10)) == 0


@pytest.mark.parametrize(
    ("serie", "esperado"),
    [
        ([1000, 1000, 1000, 1000, 1350, 1350], ("1350000", "parejo")),
        ([1000, 1000, 1000, 1000, 1700, 1700], ("1700000", "parejo")),
        ([1000, 1000, 1000, 1000, 600, 600], ("600000", "parejo")),
        # Uno solo puede ser un bono: se espera lo de siempre
        ([1000, 1000, 1000, 1000, 1000, 1350], ("1000000", "variable")),
        ([1000, 1000, 1000, 1000, 1350, 1000], ("1000000", "variable")),
        # Dos meses anotados dos veces, o con un cero de más
        ([1000, 1000, 1000, 1000, 2000, 2000], ("1000000", "variable")),
        ([1000, 1000, 1000, 1000, 10000, 10000], ("1000000", "variable")),
    ],
)
def test_aumento_grande_se_toma_con_dos_cobros(serie, esperado):
    monto, tipo = lo_que_suele_cobrar([D(v) * 1000 for v in serie])
    assert (monto, tipo) == (D(esperado[0]), esperado[1])


def test_aumento_del_35_se_espera_desde_el_segundo_cobro(db, monkeypatch):  # noqa: F811
    nuevo = D("1350000")
    p = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(4, 10)])
    p.cobra((date(2026, 10, 5), nuevo))
    assert p.esperado(date(2026, 11, 2)) == MILLON
    p.cobra((date(2026, 11, 5), nuevo))
    assert p.esperado(date(2026, 12, 2)) == nuevo


def test_ultimo_dia_del_mes_un_cero_de_menos_no_cuenta_dos_veces(db, monkeypatch):  # noqa: F811
    p = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(5, 12)])
    p.cobra((date(2026, 12, 5), D("100000")))
    for hoy in (date(2026, 12, 30), date(2026, 12, 31)):
        assert obtener_ingreso_habitual(db, p.u, hoy=hoy, moneda="ARS").monto == MILLON, hoy
