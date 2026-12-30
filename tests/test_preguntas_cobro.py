# -*- coding: utf-8 -*-
"""Pruebas S4: '¿Ya cobraste?', '¿Cuáles te entraron?', configuración y casos borde."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

from fastapi import HTTPException
import pytest
from sqlalchemy import func, select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.respuesta_cobro import RespuestaCobro
from app.models.subcategoria import Subcategoria
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.cobros import (
    CobroDichoIn,
    CobroPatchRequest,
    CobrosFormaRequest,
    RespuestaPreguntaIn,
)
from app.schemas.transaccion import TransaccionCreate, TransaccionUpdate
from app.services import (
    ajuste_saldo_service,
    cobros_persona_service,
    dias_habiles_service,
    notificacion_service,
    preguntas_cobro_service,
    transaccion_service,
)
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_v7_personas_cuentas import _compat, _cuenta, db  # noqa: F401

MILLON = D("1000000")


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


def _cat_sub(
    db, cat_nombre: str, sub_nombre: str | None = None, tipo: TipoCategoria = TipoCategoria.INGRESO  # noqa: F811
):
    cat = (
        db.query(Categoria)
        .filter(Categoria.nombre == cat_nombre, Categoria.tipo == tipo)
        .one()
    )
    if sub_nombre is None:
        return cat.id, None
    sub = (
        db.query(Subcategoria)
        .filter(Subcategoria.categoria_id == cat.id, Subcategoria.nombre == sub_nombre)
        .one()
    )
    return cat.id, sub.id


def _alta_ingreso(
    db, p: Persona, fecha: date, monto: D, sub: str = "Sueldo", cat: str = "Trabajo", cuenta=None
) -> Transaccion:  # noqa: F811
    cta = cuenta or p.cuenta
    cat_id, sub_id = _cat_sub(db, cat, sub)
    return transaccion_service.crear_transaccion(
        db,
        p.u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.INGRESO,
            monto=monto,
            moneda=cta.moneda,
            fecha=fecha,
            descripcion=sub or cat,
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            billetera_id=cta.id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
        ),
    )


def _alta_gasto(db, p: Persona, fecha: date, monto: D) -> Transaccion:  # noqa: F811
    cat_id, _ = _cat_sub(db, "Alimentación", tipo=TipoCategoria.EGRESO)
    return transaccion_service.crear_transaccion(
        db,
        p.u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=monto,
            moneda=p.cuenta.moneda,
            fecha=fecha,
            descripcion="Compra",
            categoria_id=cat_id,
            billetera_id=p.cuenta.id,
            metodo_pago=MetodoPago.DEBITO,
        ),
    )


def _saldos_y_txs(db, usuario_id) -> tuple[dict, int]:  # noqa: F811
    db.expire_all()
    cuentas = db.query(Billetera).filter(Billetera.usuario_id == usuario_id).all()
    saldos = {c.id: c.saldo_actual for c in cuentas}
    cant = db.scalar(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_id)
    )
    return saldos, int(cant or 0)


def _historia_con_margen_2(db, monkeypatch) -> Persona:  # noqa: F811
    """Persona que cobra el 5 con margen 0 a +2 (5/6..7/11)."""
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    p = Persona(db)
    fechas = (
        date(2026, 6, 5),
        date(2026, 7, 6),
        date(2026, 8, 5),
        date(2026, 9, 7),
        date(2026, 10, 5),
        date(2026, 11, 6),
    )
    for f in fechas:
        _alta_ingreso(db, p, f, MILLON)
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla="5")], mes="siempre"),
        hoy=date(2026, 11, 20),
    )
    return p


def test_margen_cero_a_dos_y_rango_uno_a_diez(db, monkeypatch):  # noqa: F811
    """El 5 con margen 0 a +2: el 7 no pregunta, el 8 sí; rango 1 a 10: el 10 no, el 11 sí."""
    p = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 7))
    assert preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 7)) is None

    fijar_hoy(monkeypatch, date(2026, 12, 8))
    preg1 = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8))
    assert preg1 is not None
    assert preg1.tipo == "cobro"
    assert preg1.texto == "¿Ya cobraste?"
    assert preg1.detalle == "Sueldo, esperado el 5/12."
    assert problemas_texto_web(preg1.texto) == []
    assert problemas_texto_web(preg1.detalle) == []
    # Pedirla dos veces devuelve la misma con el mismo id
    preg2 = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8))
    assert preg2 is not None and preg2.id == preg1.id

    # Rango del 1 al 10: el 10 no pregunta, el 11 sí
    p_r = Persona(db)
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    _alta_ingreso(db, p_r, date(2026, 11, 5), MILLON)
    cobros_persona_service.guardar_forma(
        db,
        p_r.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", desde_dia=1, hasta_dia=10)],
            mes="siempre",
        ),
        hoy=date(2026, 11, 10),
    )
    fijar_hoy(monkeypatch, date(2026, 12, 10))
    assert preguntas_cobro_service.obtener_pregunta(db, p_r.u, hoy=date(2026, 12, 10)) is None
    fijar_hoy(monkeypatch, date(2026, 12, 11))
    preg_r = preguntas_cobro_service.obtener_pregunta(db, p_r.u, hoy=date(2026, 12, 11))
    assert preg_r is not None and preg_r.texto == "¿Ya cobraste?"


def test_todavia_no_repregunta_una_sola_vez_y_nunca_mas(db, monkeypatch):  # noqa: F811
    """Todavía no el 8: no pregunta 9 ni 10; el 11 vuelve con el mismo id; después nunca más."""
    p = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    preg = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8))
    assert preg is not None
    antes = _saldos_y_txs(db, p.u.id)

    resp = preguntas_cobro_service.responder(
        db, p.u, preg.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8)
    )
    assert resp.alta is None
    assert _saldos_y_txs(db, p.u.id) == antes

    for dia in (date(2026, 12, 9), date(2026, 12, 10)):
        fijar_hoy(monkeypatch, dia)
        assert preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=dia) is None

    # El 11 vuelve a preguntar con la misma fila (mismo id)
    fijar_hoy(monkeypatch, date(2026, 12, 11))
    preg_11 = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 11))
    assert preg_11 is not None and preg_11.id == preg.id

    preguntas_cobro_service.responder(
        db, p.u, preg_11.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 11)
    )
    assert preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 11)) is None

    for dia in (date(2026, 12, 12), date(2026, 12, 15), date(2026, 12, 20)):
        fijar_hoy(monkeypatch, dia)
        assert preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=dia) is None


def test_todavia_no_tarde_pegado_y_sin_entrar_nunca(db, monkeypatch):  # noqa: F811
    """Todavía no: entra 10 días tarde; entra pegado al siguiente; no entra nunca (1 en enero)."""
    # 1. Entra 10 días tarde (15/12): cubre diciembre y lo habitual no baja
    p1 = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr1 = preguntas_cobro_service.obtener_pregunta(db, p1.u, hoy=date(2026, 12, 8))
    preguntas_cobro_service.responder(
        db, p1.u, pr1.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8)
    )
    fijar_hoy(monkeypatch, date(2026, 12, 15))
    assert p1.esperado(date(2026, 12, 15)) == MILLON
    _alta_ingreso(db, p1, date(2026, 12, 15), MILLON)
    assert p1.esperado(date(2026, 12, 15)) == D("0")
    assert p1.esperado(date(2027, 1, 2)) == MILLON

    # 2. Entra pegado al siguiente (30/12): cubre diciembre y sigue esperando enero
    p2 = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr2 = preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2026, 12, 8))
    preguntas_cobro_service.responder(
        db, p2.u, pr2.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8)
    )
    fijar_hoy(monkeypatch, date(2026, 12, 30))
    _alta_ingreso(db, p2, date(2026, 12, 30), MILLON)
    fijar_hoy(monkeypatch, date(2027, 1, 2))
    assert p2.esperado(date(2027, 1, 2)) == MILLON

    # 3. No entra nunca: el 6/1 se espera UNO solo (el de enero, no dos)
    p3 = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr3 = preguntas_cobro_service.obtener_pregunta(db, p3.u, hoy=date(2026, 12, 8))
    preguntas_cobro_service.responder(
        db, p3.u, pr3.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8)
    )
    fijar_hoy(monkeypatch, date(2027, 1, 6))
    assert p3.esperado(date(2027, 1, 6)) == MILLON


def test_una_parte_si_anotarlo_contestar_dos_veces_borrar_y_editar(db, monkeypatch):  # noqa: F811
    """Una parte ($400k de $1M -> $600k), Sí anotarlo (idempotente), borrar y editar cobro."""
    p = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    tx_parcial = _alta_ingreso(db, p, date(2026, 12, 5), D("400000"))

    fijar_hoy(monkeypatch, date(2026, 12, 8))
    assert p.esperado(date(2026, 12, 8)) == D("600000")
    preg = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8))
    assert preg is not None
    assert preg.texto == "¿Ya cobraste lo que faltaba?"
    assert preg.detalle == "Sueldo: faltan $600.000."
    assert any(b.texto == "Este mes no hay más" for b in preg.botones)
    assert problemas_texto_web(preg.texto) == []
    assert problemas_texto_web(preg.detalle) == []

    antes = _saldos_y_txs(db, p.u.id)
    r1 = preguntas_cobro_service.responder(
        db, p.u, preg.id, RespuestaPreguntaIn(respuesta="una_parte"), hoy=date(2026, 12, 8)
    )
    assert r1.alta is not None
    assert r1.alta.moneda == "ARS"
    assert r1.alta.fecha == date(2026, 12, 5)
    assert r1.alta.billetera_id == p.cuenta.id
    assert r1.alta.ultima_vez == "La última vez: $400.000."
    assert _saldos_y_txs(db, p.u.id) == antes

    # Contestar dos veces lo mismo: idempotente, devuelve lo mismo sin crear nada
    r2 = preguntas_cobro_service.responder(
        db, p.u, preg.id, RespuestaPreguntaIn(respuesta="una_parte"), hoy=date(2026, 12, 8)
    )
    assert r2.alta == r1.alta
    assert _saldos_y_txs(db, p.u.id) == antes

    # Completa el cobro -> espera 0; editar a $400k -> vuelve a esperar $600k; borrar -> $1M
    tx_resto = _alta_ingreso(db, p, date(2026, 12, 8), D("600000"))
    assert p.esperado(date(2026, 12, 8)) == D("0")
    transaccion_service.actualizar_transaccion(
        db, p.u.id, tx_resto.id, TransaccionUpdate(monto=D("100000"))
    )
    assert p.esperado(date(2026, 12, 8)) == D("500000")
    transaccion_service.eliminar_transaccion(db, p.u.id, tx_resto.id)
    transaccion_service.eliminar_transaccion(db, p.u.id, tx_parcial.id)
    assert p.esperado(date(2026, 12, 8)) == MILLON


def test_lista_actualizar_saldo_dos_cobros_826f(db, monkeypatch):  # noqa: F811
    """$300k el 1 y $400k el 5, saldo corregido el 7 en $550k tras gastar $250k: marca los dos."""
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    p = Persona(db)
    for mes in (7, 8, 9, 10, 11):
        _alta_ingreso(db, p, date(2026, mes, 1), D("300000"), sub="Sueldo")
        _alta_ingreso(db, p, date(2026, mes, 5), D("400000"), sub="Freelance y changas")
    # Dejar saldo en $0 antes de diciembre
    db.refresh(p.cuenta)
    _alta_gasto(db, p, date(2026, 11, 20), p.cuenta.saldo_actual)

    fijar_hoy(monkeypatch, date(2026, 12, 6))
    _alta_gasto(db, p, date(2026, 12, 6), D("250000"))
    fijar_hoy(monkeypatch, date(2026, 12, 7))
    ajuste_saldo_service.registrar_control(db, p.u.id, p.cuenta.id, D("550000"))

    preg = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 7))
    assert preg is not None
    assert preg.varias is True
    assert preg.texto == "¿Cuáles te entraron?"
    assert preg.detalle == "Marcá los que ya cobraste."
    assert len(preg.opciones) == 2
    assert problemas_texto_web(preg.texto) == []
    assert problemas_texto_web(preg.detalle) == []

    antes = _saldos_y_txs(db, p.u.id)
    claves = [op.valor for op in preg.opciones]
    resp = preguntas_cobro_service.responder(
        db,
        p.u,
        preg.id,
        RespuestaPreguntaIn(respuesta="marcados", marcados=claves),
        hoy=date(2026, 12, 7),
    )
    assert resp.alta is None
    assert _saldos_y_txs(db, p.u.id) == antes
    assert p.esperado(date(2026, 12, 7)) == D("0")


def test_este_mes_no_cobro_ya_no_y_409_al_cambiar_fuente(db, monkeypatch):  # noqa: F811
    """Este mes no cobro -> espera el siguiente; Ya no -> terminado; cambiar fuente -> 409."""
    p = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8))
    antes = _saldos_y_txs(db, p.u.id)
    preguntas_cobro_service.responder(
        db, p.u, pr.id, RespuestaPreguntaIn(respuesta="no_este_mes"), hoy=date(2026, 12, 8)
    )
    assert _saldos_y_txs(db, p.u.id) == antes
    assert p.esperado(date(2026, 12, 8)) == D("0")
    fijar_hoy(monkeypatch, date(2027, 1, 2))
    assert p.esperado(date(2027, 1, 2)) == MILLON

    # Ya no lo cobro -> terminado
    p2 = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr2 = preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2026, 12, 8))
    preguntas_cobro_service.responder(
        db, p2.u, pr2.id, RespuestaPreguntaIn(respuesta="ya_no"), hoy=date(2026, 12, 8)
    )
    assert p2.esperado(date(2026, 12, 8)) == D("0")
    estado = cobros_persona_service.obtener_cobros(db, p2.u, hoy=date(2026, 12, 8))
    assert estado.cobros == [] and len(estado.terminados) == 1

    # Cambiar cobro (terminarlo) con la pregunta abierta -> 409
    p3 = _historia_con_margen_2(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr3 = preguntas_cobro_service.obtener_pregunta(db, p3.u, hoy=date(2026, 12, 8))
    cid = cobros_persona_service.obtener_cobros(db, p3.u, hoy=date(2026, 12, 8)).cobros[0].id
    cobros_persona_service.editar_cobro(
        db, p3.u, cid, CobroPatchRequest(estado="terminado"), hoy=date(2026, 12, 8)
    )
    with pytest.raises(HTTPException) as exc:
        preguntas_cobro_service.responder(
            db, p3.u, pr3.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8)
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == "Esa pregunta ya no está."


def test_apagado_en_notificaciones_sin_cobros_por_dia_y_sin_fecha(db, monkeypatch):  # noqa: F811
    """Apagado en Notificaciones, sin cobros, por día y sin fecha -> None."""
    p = _historia_con_margen_2(db, monkeypatch)
    cfg = notificacion_service.obtener_configuracion(db, p.u.id)
    cfg.preguntas_cobro_activo = False
    db.commit()

    fijar_hoy(monkeypatch, date(2026, 12, 8))
    assert preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8)) is None
    assert p.esperado(date(2026, 12, 8)) == MILLON

    # Quien nunca anotó
    p_vacio = Persona(db)
    assert preguntas_cobro_service.obtener_pregunta(db, p_vacio.u, hoy=date(2026, 12, 8)) is None

    # Por día y sin fecha
    for forma in ("dia_o_trabajo", "sin_fecha"):
        px = Persona(db)
        fijar_hoy(monkeypatch, date(2026, 11, 20))
        for m in (8, 9, 10, 11):
            _alta_ingreso(db, px, date(2026, m, 5), MILLON)
        cobros_persona_service.guardar_forma(
            db,
            px.u,
            CobrosFormaRequest(cobros=[CobroDichoIn(forma=forma)], mes="siempre"),
            hoy=date(2026, 11, 20),
        )
        fijar_hoy(monkeypatch, date(2026, 12, 8))
        assert preguntas_cobro_service.obtener_pregunta(db, px.u, hoy=date(2026, 12, 8)) is None


def test_dos_trabajos_misma_sub_distinta_sub_juntos_dolares_y_semana(db, monkeypatch):  # noqa: F811
    """Dos trabajos (5 y 20), dos partes juntas, sueldo en USD y cobro semanal."""
    # 1. Dos trabajos misma subcategoría (5 y 20): responder el 5 no tapa el 20
    fijar_hoy(monkeypatch, date(2026, 11, 25))
    p = Persona(db)
    for m in (8, 9, 10, 11):
        _alta_ingreso(db, p, date(2026, m, 5), D("500000"), sub="Sueldo")
        _alta_ingreso(db, p, date(2026, m, 20), D("600000"), sub="Sueldo")
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    pr_a = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 22))
    assert pr_a is not None and "5/12" in pr_a.detalle
    preguntas_cobro_service.responder(
        db, p.u, pr_a.id, RespuestaPreguntaIn(respuesta="no_este_mes"), hoy=date(2026, 12, 22)
    )
    pr_b = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 22))
    assert pr_b is not None and "20/12" in pr_b.detalle

    # 1b. Dos trabajos en distinta subcategoría (5 y 20): independientes
    fijar_hoy(monkeypatch, date(2026, 11, 25))
    pd = Persona(db)
    for m in (8, 9, 10, 11):
        _alta_ingreso(db, pd, date(2026, m, 5), D("500000"), sub="Sueldo")
        _alta_ingreso(db, pd, date(2026, m, 20), D("400000"), sub="Freelance y changas")
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    pd_a = preguntas_cobro_service.obtener_pregunta(db, pd.u, hoy=date(2026, 12, 22))
    assert pd_a is not None and "Sueldo" in pd_a.detalle
    preguntas_cobro_service.responder(
        db, pd.u, pd_a.id, RespuestaPreguntaIn(respuesta="no_este_mes"), hoy=date(2026, 12, 22)
    )
    pd_b = preguntas_cobro_service.obtener_pregunta(db, pd.u, hoy=date(2026, 12, 22))
    assert pd_b is not None and "Freelance y changas" in pd_b.detalle

    # 2. Dos partes juntas (junto_con_id): una sola pregunta, guarda en las dos partes
    fijar_hoy(monkeypatch, date(2026, 11, 25))
    pj = Persona(db)
    for m in (8, 9, 10, 11):
        _alta_ingreso(db, pj, date(2026, m, 5), D("600000"), sub="Sueldo")
        _alta_ingreso(db, pj, date(2026, m, 10), D("400000"), sub="Bonos y extras")
    lista_j = cobros_persona_service.obtener_cobros(db, pj.u, hoy=date(2026, 11, 25))
    cobros_persona_service.juntar_cobros(
        db, pj.u, [lista_j.cobros[0].id, lista_j.cobros[1].id], hoy=date(2026, 11, 25)
    )
    fijar_hoy(monkeypatch, date(2026, 12, 12))
    prj = preguntas_cobro_service.obtener_pregunta(db, pj.u, hoy=date(2026, 12, 12))
    assert prj is not None and "5/12" in prj.detalle
    preguntas_cobro_service.responder(
        db, pj.u, prj.id, RespuestaPreguntaIn(respuesta="no_este_mes"), hoy=date(2026, 12, 12)
    )
    assert preguntas_cobro_service.obtener_pregunta(db, pj.u, hoy=date(2026, 12, 12)) is None
    assert pj.esperado(date(2026, 12, 12)) == D("0")

    # 3. Sueldo en dólares
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    pu = Persona(db)
    cta_usd = _cuenta(db, pu.u, "Banco USD", Moneda.USD, D("0"))
    for m in (8, 9, 10, 11):
        _alta_ingreso(db, pu, date(2026, m, 5), D("1500"), cuenta=cta_usd)
    fijar_hoy(monkeypatch, date(2026, 12, 7))
    pru = preguntas_cobro_service.obtener_pregunta(db, pu.u, hoy=date(2026, 12, 7))
    assert pru is not None and pru.texto == "¿Ya cobraste?"
    ru = preguntas_cobro_service.responder(
        db, pu.u, pru.id, RespuestaPreguntaIn(respuesta="si"), hoy=date(2026, 12, 7)
    )
    assert ru.alta is not None and ru.alta.moneda == "USD"
    assert ru.alta.ultima_vez == "La última vez: US$1.500."

    # 4. Cobro por semana (viernes)
    fijar_hoy(monkeypatch, date(2026, 11, 28))
    ps = Persona(db)
    viernes = date(2026, 9, 11)
    for i in range(12):
        _alta_ingreso(db, ps, viernes + timedelta(days=7 * i), D("200000"))
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    prs = preguntas_cobro_service.obtener_pregunta(db, ps.u, hoy=date(2026, 12, 5))
    assert prs is not None and "4/12" in prs.detalle
    assert prs.botones[3].texto == "Esta semana no cobro"
    filas_r = db.execute(select(RespuestaCobro).where(RespuestaCobro.usuario_id == ps.u.id)).scalars().all()
    assert len(filas_r) == 1
