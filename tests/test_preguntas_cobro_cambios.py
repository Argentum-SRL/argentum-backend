# -*- coding: utf-8 -*-
"""Pruebas S4: cambio de monto (nuevo/extra/no_se), cambio de fecha y ofrecer el modo."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.inicio_mes import InicioMes
from app.models.respuesta_cobro import RespuestaCobro
from app.schemas.cobros import (
    CobroDichoIn,
    CobroPatchRequest,
    CobrosFormaRequest,
    RespuestaPreguntaIn,
)
from app.services import (
    cobros_persona_service,
    dias_habiles_service,
    preguntas_cobro_service,
)
from app.services.dashboard_service import get_ciclo_fechas, get_date_by_rule
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_preguntas_cobro import MILLON, _alta_ingreso, _saldos_y_txs
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401


@pytest.fixture(autouse=True)
def feriados_fijos(_compat):  # noqa: F811
    """Carga los feriados fijos de prueba y restaura la caché al terminar."""
    prev = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2030):
        dias_habiles_service._feriados_cache[anio] = [f for f in FERIADOS if f.year == anio]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(prev)


def _persona_sueldo_fijo(db, monkeypatch, hasta_mes: int = 10) -> Persona:  # noqa: F811
    fijar_hoy(monkeypatch, date(2026, hasta_mes, 10))
    p = Persona(db, ciclo=("dia_fijo", "1"))
    for m in range(6, hasta_mes + 1):
        _alta_ingreso(db, p, date(2026, m, 5), MILLON)
    return p


# ------------------------------------------------------------------------------
# Cambio de monto: retroactivo, bono, aguinaldo, nuevo, extra, no_se
# ------------------------------------------------------------------------------


def test_cambio_monto_retroactivo_no_pregunta_bono_si_y_aguinaldo_no(db, monkeypatch):  # noqa: F811
    """+$300k sobre $1M no pregunta; +$600k sí; +50% en dic (aguinaldo junto) no pregunta."""
    # 1. Retroactivo de $300k ($1.3M < 1.5x $1M) -> no pregunta
    p1 = _persona_sueldo_fijo(db, monkeypatch, hasta_mes=10)
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    _alta_ingreso(db, p1, date(2026, 11, 5), D("1300000"))
    assert preguntas_cobro_service.obtener_pregunta(db, p1.u, hoy=date(2026, 11, 10)) is None

    # 2. Bono de $600k ($1.6M >= 1.5x $1M) -> sí pregunta
    p2 = _persona_sueldo_fijo(db, monkeypatch, hasta_mes=10)
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    _alta_ingreso(db, p2, date(2026, 11, 5), D("1600000"))
    preg = preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2026, 11, 10))
    assert preg is not None
    assert preg.tipo == "cambio_monto"
    assert preg.texto == "¿Es lo que vas a cobrar ahora o hubo algo extra?"
    assert preg.detalle == "Sueldo del 5/11: $1.600.000."
    assert problemas_texto_web(preg.texto) == []
    assert problemas_texto_web(preg.detalle) == []

    # 3. Aguinaldo cargado junto en diciembre (+50% en Sueldo) -> no pregunta
    p3 = _persona_sueldo_fijo(db, monkeypatch, hasta_mes=11)
    fijar_hoy(monkeypatch, date(2026, 12, 10))
    _alta_ingreso(db, p3, date(2026, 12, 5), D("1500000"))
    assert preguntas_cobro_service.obtener_pregunta(db, p3.u, hoy=date(2026, 12, 10)) is None


def test_cambio_monto_nuevo_extra_y_no_se(db, monkeypatch):  # noqa: F811
    """nuevo espera el monto nuevo; extra sigue con el anterior; no_se no cambia nada."""
    # 1. 'nuevo' -> espera $1.600.000 el próximo mes
    p_n = _persona_sueldo_fijo(db, monkeypatch, hasta_mes=10)
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    _alta_ingreso(db, p_n, date(2026, 11, 5), D("1600000"))
    pr_n = preguntas_cobro_service.obtener_pregunta(db, p_n.u, hoy=date(2026, 11, 10))
    antes = _saldos_y_txs(db, p_n.u.id)
    preguntas_cobro_service.responder(
        db, p_n.u, pr_n.id, RespuestaPreguntaIn(respuesta="nuevo"), hoy=date(2026, 11, 10)
    )
    assert _saldos_y_txs(db, p_n.u.id) == antes
    fijar_hoy(monkeypatch, date(2026, 12, 2))
    assert p_n.esperado(date(2026, 12, 2)) == D("1600000")

    # 2. 'extra' -> el mes siguiente sigue esperando $1.000.000
    p_e = _persona_sueldo_fijo(db, monkeypatch, hasta_mes=10)
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    _alta_ingreso(db, p_e, date(2026, 11, 5), D("1600000"))
    pr_e = preguntas_cobro_service.obtener_pregunta(db, p_e.u, hoy=date(2026, 11, 10))
    preguntas_cobro_service.responder(
        db, p_e.u, pr_e.id, RespuestaPreguntaIn(respuesta="extra"), hoy=date(2026, 11, 10)
    )
    fijar_hoy(monkeypatch, date(2026, 12, 2))
    assert p_e.esperado(date(2026, 12, 2)) == MILLON

    # 3. 'no_se' -> no cambia nada y no vuelve a preguntar antes de 62 días
    p_s = _persona_sueldo_fijo(db, monkeypatch, hasta_mes=10)
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    esp_antes = p_s.esperado(date(2026, 12, 2))
    _alta_ingreso(db, p_s, date(2026, 11, 5), D("1600000"))
    pr_s = preguntas_cobro_service.obtener_pregunta(db, p_s.u, hoy=date(2026, 11, 10))
    preguntas_cobro_service.responder(
        db, p_s.u, pr_s.id, RespuestaPreguntaIn(respuesta="no_se"), hoy=date(2026, 11, 10)
    )
    fijar_hoy(monkeypatch, date(2026, 12, 2))
    assert p_s.esperado(date(2026, 12, 2)) == esp_antes
    # Otro bono 30 días después (dentro de 62 días): no vuelve a preguntar
    fijar_hoy(monkeypatch, date(2026, 12, 6))
    _alta_ingreso(db, p_s, date(2026, 12, 5), D("2000000"))
    assert preguntas_cobro_service.obtener_pregunta(db, p_s.u, hoy=date(2026, 12, 6)) is None


# ------------------------------------------------------------------------------
# Cambio de fecha: si, no, nunca, semana y 409 si ya no aplica
# ------------------------------------------------------------------------------


def _persona_cambio_a_ultimo_habil(db, monkeypatch) -> Persona:  # noqa: F811
    """Dijo el 5 de cada mes el 10/8, luego cobró el último día hábil en sep, oct y nov."""
    fijar_hoy(monkeypatch, date(2026, 8, 10))
    p = Persona(db, ciclo=("dia_fijo", "1"))
    for m in (6, 7, 8):
        _alta_ingreso(db, p, date(2026, m, 5), MILLON)
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla="5")], mes="siempre"),
        hoy=date(2026, 8, 10),
    )
    for m in (9, 10, 11):
        f_uh = get_date_by_rule("ultimo_dia_habil", m, 2026)
        fijar_hoy(monkeypatch, f_uh)
        _alta_ingreso(db, p, f_uh, MILLON)
    return p


def test_cambio_fecha_si_no_nunca_y_409(db, monkeypatch):  # noqa: F811
    """3 cobros el último hábil -> pregunta y actualiza con 'si'; 'no' espera 3 más; 'nunca' corta."""
    # 1. Respuesta 'si'
    p1 = _persona_cambio_a_ultimo_habil(db, monkeypatch)
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    preg = preguntas_cobro_service.obtener_pregunta(db, p1.u, hoy=hoy)
    assert preg is not None
    assert preg.tipo == "cambio_fecha"
    assert preg.texto == "Estás cobrando el último día hábil. ¿Lo cambio?"
    assert preg.detalle is None
    assert problemas_texto_web(preg.texto) == []

    preguntas_cobro_service.responder(
        db, p1.u, preg.id, RespuestaPreguntaIn(respuesta="si"), hoy=hoy
    )
    estado = cobros_persona_service.obtener_cobros(db, p1.u, hoy=hoy)
    assert estado.cobros[0].regla == "ultimo_dia_habil"
    assert estado.cobros[0].texto == "Último día hábil"

    # 2. Respuesta 'no' -> no pregunta hasta otros 3 cobros posteriores
    p2 = _persona_cambio_a_ultimo_habil(db, monkeypatch)
    fijar_hoy(monkeypatch, hoy)
    pr2 = preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=hoy)
    assert pr2 is not None
    preguntas_cobro_service.responder(
        db, p2.u, pr2.id, RespuestaPreguntaIn(respuesta="no"), hoy=hoy
    )
    assert preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=hoy) is None
    # Dos meses más -> todavía no pregunta
    for anio, mes in ((2026, 12), (2027, 1)):
        f_uh = get_date_by_rule("ultimo_dia_habil", mes, anio)
        fijar_hoy(monkeypatch, f_uh)
        _alta_ingreso(db, p2, f_uh, MILLON)
    fijar_hoy(monkeypatch, date(2027, 2, 1))
    assert preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2027, 2, 1)) is None
    # El tercero (febrero) -> vuelve a preguntar
    f_feb = get_date_by_rule("ultimo_dia_habil", 2, 2027)
    fijar_hoy(monkeypatch, f_feb)
    _alta_ingreso(db, p2, f_feb, MILLON)
    fijar_hoy(monkeypatch, date(2027, 3, 1))
    pr2_b = preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2027, 3, 1))
    assert pr2_b is not None and pr2_b.tipo == "cambio_fecha"

    # 3. Respuesta 'nunca' -> nunca más pregunta aunque pasen 3 cobros más
    preguntas_cobro_service.responder(
        db, p2.u, pr2_b.id, RespuestaPreguntaIn(respuesta="nunca"), hoy=date(2027, 3, 1)
    )
    for mes in (3, 4, 5):
        f_uh = get_date_by_rule("ultimo_dia_habil", mes, 2027)
        fijar_hoy(monkeypatch, f_uh)
        _alta_ingreso(db, p2, f_uh, MILLON)
    fijar_hoy(monkeypatch, date(2027, 6, 1))
    assert preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2027, 6, 1)) is None

    # 4. Si el cobro ya se editó antes de responder -> 409
    p3 = _persona_cambio_a_ultimo_habil(db, monkeypatch)
    fijar_hoy(monkeypatch, hoy)
    pr3 = preguntas_cobro_service.obtener_pregunta(db, p3.u, hoy=hoy)
    cid = cobros_persona_service.obtener_cobros(db, p3.u, hoy=hoy).cobros[0].id
    cobros_persona_service.editar_cobro(
        db, p3.u, cid, CobroPatchRequest(forma="mes", regla="ultimo_dia_habil"), hoy=hoy
    )
    with pytest.raises(HTTPException) as exc:
        preguntas_cobro_service.responder(
            db, p3.u, pr3.id, RespuestaPreguntaIn(respuesta="si"), hoy=hoy
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == "Esa pregunta ya no está."


# ------------------------------------------------------------------------------
# Ofrecer el modo: sin descalce no ofrece; con descalce ofrece con preview; si / no / > 7 días
# ------------------------------------------------------------------------------


def _persona_descalzada_fijo(db, monkeypatch) -> Persona:  # noqa: F811
    """Ciclo fijo día 1, cobra entre el 28 y el 3: algunos meses tienen 0 o 2 cobros."""
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    p = Persona(db, ciclo=("dia_fijo", "1"))
    fechas = (
        date(2026, 7, 30),
        date(2026, 9, 2),   # agosto tuvo 0 cobros
        date(2026, 9, 30),  # septiembre tuvo 2 cobros
        date(2026, 11, 2),  # octubre tuvo 0 cobros
        date(2026, 12, 2),
    )
    for f in fechas:
        _alta_ingreso(db, p, f, MILLON)
    return p


def test_ofrecer_modo_condiciones_si_no_y_vencimiento_7_dias(db, monkeypatch):  # noqa: F811
    """Sin descalce nunca ofrece; con descalce ofrece con preview; 'no' cierra; 'si' activa."""
    # 1. Quien siempre cobra 1 vez por cada mes de siempre: nunca ve el ofrecimiento
    p_ok = _persona_sueldo_fijo(db, monkeypatch, hasta_mes=11)
    fijar_hoy(monkeypatch, date(2026, 12, 2))
    assert preguntas_cobro_service.obtener_pregunta(db, p_ok.u, hoy=date(2026, 12, 2)) is None

    # 2. Descalzado: ofrece con preview y 'no' deja en fijo para siempre
    p_no = _persona_descalzada_fijo(db, monkeypatch)
    hoy = date(2026, 12, 5)
    fijar_hoy(monkeypatch, hoy)
    preg = preguntas_cobro_service.obtener_pregunta(db, p_no.u, hoy=hoy)
    assert preg is not None
    assert preg.tipo == "ofrecer_modo"
    assert preg.texto.endswith("¿Querés que tu mes arranque cuando cobrás?")
    assert preg.detalle == "Este mes iría del 2/12 al 30/12."
    assert problemas_texto_web(preg.texto) == []
    assert problemas_texto_web(preg.detalle) == []

    preguntas_cobro_service.responder(
        db, p_no.u, preg.id, RespuestaPreguntaIn(respuesta="no"), hoy=hoy
    )
    db.refresh(p_no.u)
    assert p_no.u.mes_modo == "fijo"
    assert preguntas_cobro_service.obtener_pregunta(db, p_no.u, hoy=hoy) is None
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    assert preguntas_cobro_service.obtener_pregunta(db, p_no.u, hoy=date(2026, 12, 20)) is None

    # 3. Respuesta 'si' -> pasa a mes_modo 'cobro' y crea inicios_mes
    p_si = _persona_descalzada_fijo(db, monkeypatch)
    fijar_hoy(monkeypatch, hoy)
    pr_si = preguntas_cobro_service.obtener_pregunta(db, p_si.u, hoy=hoy)
    assert pr_si is not None and pr_si.tipo == "ofrecer_modo"
    preguntas_cobro_service.responder(
        db, p_si.u, pr_si.id, RespuestaPreguntaIn(respuesta="si"), hoy=hoy
    )
    db.refresh(p_si.u)
    assert p_si.u.mes_modo == "cobro"
    inicios = db.execute(select(InicioMes).where(InicioMes.usuario_id == p_si.u.id)).scalars().all()
    assert [(i.fecha, i.origen) for i in inicios] == [(date(2026, 12, 2), "cobro")]
    # El mes que queda es el que decía la pregunta.
    db.expire_all()
    assert get_ciclo_fechas(p_si.u, hoy) == (date(2026, 12, 2), date(2026, 12, 30))

    # 4. Mostrada hace más de 7 días sin contestar: ya no se muestra
    p_exp = _persona_descalzada_fijo(db, monkeypatch)
    fijar_hoy(monkeypatch, hoy)
    pr_exp = preguntas_cobro_service.obtener_pregunta(db, p_exp.u, hoy=hoy)
    assert pr_exp is not None
    fila_exp = db.get(RespuestaCobro, pr_exp.id)
    assert fila_exp is not None
    fila_exp.preguntada_en = fila_exp.preguntada_en - timedelta(days=8)
    db.commit()
    assert preguntas_cobro_service.obtener_pregunta(db, p_exp.u, hoy=hoy) is None
