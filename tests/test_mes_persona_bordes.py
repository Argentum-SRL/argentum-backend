# -*- coding: utf-8 -*-
"""S3: casos de borde del mes que sigue al cobro (cambios de trabajo, plata grande, licencias)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
import random

import pytest
from sqlalchemy import select

from app.models.inicio_mes import InicioMes
from app.models.transaccion import Transaccion
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, CobrosFormaRequest
from app.services import cobros_persona_service, mes_persona_service
from app.services.dashboard_service import get_ciclo_fechas
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_mes_persona import COBROS_MARGEN, MILLON, feriados_fijos  # noqa: F401
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401

NOV, DIC = date(2026, 11, 7), date(2026, 12, 4)
EL_5 = CobroDichoIn(forma="mes", regla="5", arranca_mes=True)


class Caso:
    """Una persona que ya eligió con qué cobro arranca su mes, y su reloj."""

    def __init__(self, db, monkeypatch, hoy, cobros, forma=None, siempre="5"):  # noqa: F811
        self.db, self.monkeypatch = db, monkeypatch
        self.p = Persona(db, ("dia_fijo", siempre))
        fijar_hoy(monkeypatch, hoy)
        self.p.cobra(*cobros)
        if forma is not None:
            self.respuesta = cobros_persona_service.guardar_forma(
                db, self.p.u, CobrosFormaRequest(cobros=forma, mes="cuando_cobro"), hoy=hoy
            )

    def dia(self, hoy, *montos, sub="Sueldo"):
        """Pasa el día: carga lo que cobró hoy y corre la revisión diaria."""
        fijar_hoy(self.monkeypatch, hoy)
        if montos:
            self.p.cobra(*[(hoy, m) for m in montos], sub=sub)
        mes_persona_service.revisar(self.db, self.p.u, hoy=hoy)
        return get_ciclo_fechas(self.p.u, hoy)

    def filas(self):
        """Los comienzos guardados con su origen."""
        consulta = (
            select(InicioMes).where(InicioMes.usuario_id == self.p.u.id).order_by(InicioMes.fecha)
        )
        return [(f.fecha, f.origen) for f in self.db.execute(consulta).scalars()]

    def fechas(self):
        return [f for f, _ in self.filas()]


@pytest.fixture
def con_margen(db, monkeypatch):  # noqa: F811
    """Cobra $1.000.000 cerca del 5; el mes en curso arrancó el 7/11."""
    cobros = [(f, MILLON) for f in COBROS_MARGEN] + [(NOV, MILLON)]
    return Caso(db, monkeypatch, date(2026, 11, 10), cobros, [EL_5])


def test_plata_grande_por_unica_vez_no_arranca(con_margen):
    con_margen.dia(date(2026, 11, 25), D("8000000"), sub="Ventas")
    con_margen.dia(date(2026, 12, 3), D("8000000"), sub="Bonos y extras")
    con_margen.dia(date(2026, 12, 7), MILLON)
    con_margen.dia(date(2026, 12, 18), D("500000"), sub="Aguinaldo")
    assert con_margen.fechas() == [NOV, date(2026, 12, 7)]


def test_tres_meses_sin_cobrar_y_vuelve(con_margen):
    """Licencia: rige el día de siempre, y el primer cobro que vuelve arranca el mes."""
    hoy = date(2026, 11, 11)
    while hoy < date(2027, 3, 4):
        inicio, fin = con_margen.dia(hoy)
        assert inicio <= hoy <= fin
        hoy += timedelta(days=1)
    assert con_margen.filas() == [
        (NOV, "cobro"),
        (date(2026, 12, 5), "siempre"),
        (date(2027, 1, 5), "siempre"),
        (date(2027, 2, 5), "siempre"),
    ]
    con_margen.dia(date(2027, 3, 4), MILLON)
    assert con_margen.filas()[-1] == (date(2027, 3, 4), "cobro")


def test_sueldo_que_sube_y_baja(con_margen):
    con_margen.dia(DIC, D("2500000"))
    con_margen.dia(date(2027, 1, 5), D("1200000"))
    con_margen.dia(date(2027, 2, 5), D("600000"))
    assert con_margen.fechas() == [NOV, DIC, date(2027, 1, 5), date(2027, 2, 5)]


def test_editar_fecha_y_monto(con_margen, db):  # noqa: F811
    con_margen.dia(DIC, MILLON)
    fijar_hoy(con_margen.monkeypatch, date(2026, 12, 10))
    tx = db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == con_margen.p.u.id, Transaccion.fecha == DIC
        )
    ).scalars().one()
    tx.fecha = date(2026, 12, 6)
    db.commit()
    assert con_margen.fechas() == [NOV, date(2026, 12, 6)]
    tx.monto = D("100000")
    db.commit()
    assert con_margen.fechas() == [NOV]
    tx.monto = MILLON
    db.commit()
    assert con_margen.fechas() == [NOV, date(2026, 12, 6)]


@pytest.mark.parametrize("semilla", range(4))
def test_el_orden_de_carga_no_importa(con_margen, semilla):
    """Carga tres ingresos de enero juntos, en cualquier orden: arranca el mismo día."""
    con_margen.dia(DIC, MILLON)
    fijar_hoy(con_margen.monkeypatch, date(2027, 1, 13))
    cobros = [(8, MILLON), (3, D("200000")), (12, D("900000"))]
    random.Random(semilla).shuffle(cobros)
    for dia, monto in cobros:
        con_margen.p.cobra((date(2027, 1, dia), monto))
    assert con_margen.fechas() == [NOV, DIC, date(2027, 1, 8)]


def test_termina_un_trabajo_y_arranca_con_el_otro(db, monkeypatch):  # noqa: F811
    """El mes cerrado no se mueve cuando pasa a arrancar con otro cobro."""
    cobros = [
        (date(2026, m, d), monto)
        for m in range(6, 12)
        for d, monto in ((5, D("300000")), (12, D("900000")))
    ]
    caso = Caso(
        db, monkeypatch, date(2026, 11, 20), cobros, [EL_5, CobroDichoIn(forma="mes", regla="12")]
    )
    caso.dia(date(2026, 12, 5), D("300000"))
    caso.dia(date(2026, 12, 12), D("900000"))
    assert caso.fechas() == [date(2026, 11, 5), date(2026, 12, 5)]

    hoy = date(2026, 12, 20)
    fijar_hoy(monkeypatch, hoy)
    el_5 = next(c for c in caso.respuesta.cobros if c.arranca_mes)
    cobros_persona_service.editar_cobro(
        db, caso.p.u, el_5.id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    # Sin cobro que arranque no espera a nadie: rige el día de siempre.
    assert caso.dia(date(2027, 1, 6)) == (date(2027, 1, 5), date(2027, 2, 4))

    hoy = date(2027, 1, 6)
    el_12 = cobros_persona_service.obtener_cobros(db, caso.p.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, caso.p.u, el_12.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    caso.dia(date(2027, 1, 12), D("900000"))
    assert caso.fechas() == [date(2026, 11, 5), date(2026, 12, 5), date(2027, 1, 12)]


def test_recien_llega_sin_nada_cargado(db, monkeypatch):  # noqa: F811
    """Sin historia: día de siempre, y la changa que cayó cerca deja el lugar al sueldo."""
    caso = Caso(db, monkeypatch, date(2026, 11, 20), [], [EL_5])
    assert caso.filas() == [(date(2026, 11, 5), "siempre")]
    caso.dia(date(2026, 12, 3), D("20000"), sub="Freelance y changas")
    caso.dia(date(2026, 12, 7), MILLON)
    caso.dia(date(2027, 1, 6), MILLON)
    assert caso.fechas() == [date(2026, 11, 5), date(2026, 12, 7), date(2027, 1, 6)]


def test_dia_de_siempre_lejos_del_cobro(db, monkeypatch):  # noqa: F811
    """Tenía el mes desde el 1 y cobra el 20: igual arranca cada vez que cobra."""
    cobros = [(date(2026, m, 20), MILLON) for m in range(6, 12)]
    hoy = date(2026, 11, 25)
    caso = Caso(db, monkeypatch, hoy, cobros, siempre="1")
    cobro = cobros_persona_service.obtener_cobros(db, caso.p.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, caso.p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    while hoy < date(2027, 2, 25):
        hoy += timedelta(days=1)
        caso.dia(hoy, *([MILLON] if hoy.day == 20 else []))
    assert caso.fechas() == [
        date(2026, 11, 20), date(2026, 12, 20), date(2027, 1, 20), date(2027, 2, 20)
    ]


def test_un_cobro_viejo_cargado_tarde_no_mueve_meses_viejos(con_margen):
    """Con enero y febrero ya empezados, cargar otro cobro de diciembre no cambia diciembre."""
    con_margen.dia(date(2026, 12, 17))
    assert con_margen.filas()[-1] == (NOV, "cobro")
    con_margen.dia(date(2026, 12, 18))
    con_margen.dia(date(2027, 1, 6), MILLON)
    con_margen.dia(date(2027, 2, 5), MILLON)
    antes = con_margen.filas()
    assert (date(2026, 12, 5), "siempre") in antes
    con_margen.p.cobra((DIC, MILLON))
    assert con_margen.filas() == antes


def test_esperando_mucho_no_suma_dos_cobros(db, monkeypatch):  # noqa: F811
    """Cobra del 1 al 10 con el mes desde el 1: hasta el 17 falta un cobro, nunca dos."""
    cobros = [(date(2026, m, 5), MILLON) for m in range(8, 12)]
    rango = CobroDichoIn(forma="mes", desde_dia=1, hasta_dia=10, arranca_mes=True)
    caso = Caso(db, monkeypatch, date(2026, 11, 20), cobros, [rango], siempre="1")
    caso.p.u.ciclo_valor = "1"  # el día de siempre no coincide con el cobro
    db.commit()
    for dia in range(1, 18):
        hoy = date(2026, 12, dia)
        assert caso.dia(hoy) == (date(2026, 11, 5), hoy)
        fin_de_mes = caso.p.fin_de_mes(hoy)
        assert (fin_de_mes.fin_ciclo, fin_de_mes.ingreso_esperado) == (date(2026, 12, 31), MILLON)
    assert caso.dia(date(2026, 12, 18)) == (date(2026, 12, 1), date(2026, 12, 31))
    assert caso.p.esperado(date(2026, 12, 18)) == D("0")
