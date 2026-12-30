# -*- coding: utf-8 -*-
"""Quien arranca el mes al cobrar: el cobro que abre el mes que viene no cuenta en el fin de mes de este."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.models.usuario import Moneda
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, CobrosFormaRequest
from app.services import (
    aviso_fin_de_mes_service,
    cobros_persona_service,
    fin_de_mes_service,
    mes_persona_service,
)
from app.services.fin_de_mes_textos import mensaje_wpp, textos_tarjeta
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_mes_persona import MILLON, feriados_fijos  # noqa: F401
from tests.test_v7_personas_cuentas import _compat, _cuenta, db  # noqa: F401

CERO = D("0")
MESES = [(2026, m) for m in range(4, 13)] + [(2027, 1), (2027, 2)]
ALTA = date(2026, 11, 28)
SUELDO = "Sueldo"
CHANGAS = "Freelance y changas"
CASOS = [
    (9, 9, 8, 8, 10, 8, 8, 8, 8, 10, 8),
    (9, 10, 12, 8, 11, 8, 8, 9, 10, 9, 8),
    (25, 22, 28, 24, 26, 25, 26, 25, 24, 23, 28),
    (5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5),
]


def _del_mes(dias, monto=MILLON, sub=SUELDO):
    return [(date(a, m, d), monto, sub) for (a, m), d in zip(MESES, dias)]


def _elegir(db, p, nose=False, dicho=None):  # noqa: F811
    """Elige "cuando cobro": con el cobro de la lista, sin saber el día o diciendo cómo cobra."""
    if nose or dicho:
        forma = dicho or [CobroDichoIn(forma="mes", arranca_mes=True)]
        cobros_persona_service.guardar_forma(
            db, p.u, CobrosFormaRequest(cobros=forma, mes="cuando_cobro"), hoy=ALTA)
        return
    lista = cobros_persona_service.obtener_cobros(db, p.u, hoy=ALTA).cobros
    cobro = max((c for c in lista if c.puede_arrancar), key=lambda c: (SUELDO in c.nombre, c.arranca_mes))
    cobros_persona_service.editar_cobro(db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=ALTA)


def _vivir(db, monkeypatch, cobros, hasta=date(2027, 2, 20), cada=3, elegir=_elegir, **kw):  # noqa: F811
    """Elige "cuando cobro" el 28/11 y vive hasta `hasta`; devuelve la persona y [(día, fin de mes)]."""
    fijar_hoy(monkeypatch, ALTA)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    for f, monto, sub in cobros:
        if f <= ALTA:
            p.cobra((f, monto), sub=sub)
    elegir(db, p, **kw)
    salida, dia = [], ALTA
    while dia < hasta:
        dia += timedelta(days=1)
        fijar_hoy(monkeypatch, dia)
        for f, monto, sub in cobros:
            if f == dia:
                p.cobra((f, monto), sub=sub)
        # Los días cerca del cobro se miran todos: ahí se mueve la fecha
        cerca = any(abs((f - dia).days) <= 2 for f, _, _ in cobros)
        if not cerca and dia.toordinal() % cada:
            continue
        mes_persona_service.revisar(db, p.u, hoy=dia)
        db.expire_all()
        salida.append((dia, p.fin_de_mes(dia)))
    return p, salida


def _sin_espera(vistos):
    return [(dia, r) for dia, r in vistos if not r.esperando_cobro]


@pytest.mark.parametrize("nose", [False, True])
@pytest.mark.parametrize("dias", CASOS)
def test_un_sueldo_nunca_cuenta_el_siguiente(db, monkeypatch, dias, nose):  # noqa: F811
    """Ni en el número ni en "Suele entrarte algo más"."""
    _, vistos = _vivir(db, monkeypatch, _del_mes(dias), nose=nose)
    for dia, r in _sin_espera(vistos):
        assert (r.ingreso_esperado, r.ingreso_posible) == (CERO, CERO), (dia, r.fin_ciclo, r.proximo_ingreso)


@pytest.mark.parametrize("dicho, dias", [
    (CobroDichoIn(forma="mes", regla="9", arranca_mes=True), CASOS[0]),
    (CobroDichoIn(forma="mes", desde_dia=8, hasta_dia=12, arranca_mes=True), CASOS[1]),
    (CobroDichoIn(forma="mes", desde_dia=22, hasta_dia=28, arranca_mes=True), CASOS[2]),
])
def test_dijo_el_dia_o_el_rango_y_el_numero_alto_no_suma_otro_sueldo(db, monkeypatch, dicho, dias):  # noqa: F811
    _, vistos = _vivir(db, monkeypatch, _del_mes(dias), dicho=[dicho])
    for dia, r in _sin_espera(vistos):
        assert (r.ingreso_esperado, r.ingreso_posible) == (CERO, CERO), (dia, r.fin_ciclo, r.proximo_ingreso)


@pytest.mark.parametrize("dias", CASOS)
def test_esperando_el_cobro_cuenta_uno_solo(db, monkeypatch, dias):  # noqa: F811
    """El sueldo de febrero no llega: se cuenta ese, nunca también el de marzo."""
    _, vistos = _vivir(db, monkeypatch, _del_mes(dias[:-1]), hasta=date(2027, 3, 1), cada=1)
    espera = [(dia, r) for dia, r in vistos if r.esperando_cobro and dia > date(2027, 2, 1)]
    assert espera and any(r.ingreso_esperado == MILLON for _, r in espera)
    for dia, r in espera:
        assert r.ingreso_esperado <= MILLON and r.ingreso_posible <= MILLON, (dia, r.fin_ciclo)


def test_no_sabe_el_dia_y_un_mes_no_cobro(db, monkeypatch):  # noqa: F811
    """Sin el sueldo de enero la app deja de reconocer su cobro: igual no cuenta el que abre el mes que viene."""
    cobros = [c for c in _del_mes((10, 10, 10, 10, 10, 10, 9, 13, 10, 11, 9))
              if (c[0].year, c[0].month) != (2027, 1)]
    _, vistos = _vivir(db, monkeypatch, cobros, nose=True, hasta=date(2027, 2, 8), cada=2)
    febrero = [(dia, r) for dia, r in _sin_espera(vistos) if dia >= date(2027, 1, 22)]
    assert febrero
    for dia, r in febrero:
        assert (r.ingreso_esperado, r.ingreso_posible) == (CERO, CERO), (dia, r.fin_ciclo, r.proximo_ingreso)


def _nunca_de_mas(vistos, sueldo, resto):
    """Nunca suma más de lo que de verdad entra antes del sueldo que abre el mes que viene; y lo otro sí lo cuenta."""
    contados = 0
    for dia, r in _sin_espera(vistos):
        abre = min((f for f, _, _ in sueldo if f > dia), default=None)
        if abre is None or dia < min(f for f, _, _ in sueldo if f > ALTA):
            continue
        real = sum((m for f, m, _ in resto if dia < f < abre), CERO)
        assert r.ingreso_esperado <= real and r.ingreso_posible <= real, (dia, r.fin_ciclo, r.proximo_ingreso, real)
        contados += real > CERO and r.ingreso_esperado == real
    assert contados > 5


@pytest.mark.parametrize("nose", [False, True])
@pytest.mark.parametrize("sub", [CHANGAS, SUELDO])
def test_el_otro_trabajo_se_sigue_contando(db, monkeypatch, nose, sub):  # noqa: F811
    """El otro trabajo, cargado aparte o también como sueldo."""
    sueldo, otro = _del_mes(CASOS[1]), _del_mes([25] * 11, D("400000"), sub)
    _, vistos = _vivir(db, monkeypatch, sueldo + otro, nose=nose)
    _nunca_de_mas(vistos, sueldo, otro)


def test_sueldo_en_dos_partes(db, monkeypatch):  # noqa: F811
    """Mitad y, cinco días después, la otra mitad: falta la segunda, y nunca la primera del mes que viene."""
    mitad = MILLON / 2
    primera, segunda = _del_mes(CASOS[1], mitad), _del_mes([d + 5 for d in CASOS[1]], mitad)
    _, vistos = _vivir(db, monkeypatch, primera + segunda)
    for dia, r in _sin_espera(vistos):
        ultima = max((f for f, _, _ in primera if f <= dia))
        falta = mitad if ultima > ALTA and dia < ultima + timedelta(days=5) else CERO
        if ultima > ALTA:
            assert r.ingreso_esperado <= falta, (dia, r.fin_ciclo, r.proximo_ingreso)
            assert r.ingreso_posible - falta < mitad / 4, (dia, r.fin_ciclo, r.ingreso_posible)


def test_por_quincena_cuenta_la_segunda_y_no_la_primera_que_viene(db, monkeypatch):  # noqa: F811
    medio = MILLON / 2
    primera, segunda = _del_mes(CASOS[1], medio), _del_mes([24] * 11, medio)
    dicho = [CobroDichoIn(forma="quincena", desde_dia=9, hasta_dia=24, arranca_mes=True)]
    _, vistos = _vivir(db, monkeypatch, primera + segunda, dicho=dicho)
    _nunca_de_mas(vistos, primera, segunda)


def test_lo_que_entra_aparte_sigue_en_el_numero_alto(db, monkeypatch):  # noqa: F811
    """Vende algo a mitad de cada mes, por montos distintos: eso sí puede entrar antes del fin."""
    cobros = _del_mes(CASOS[1])
    for i, (a, m) in enumerate(MESES):
        cobros += [(date(a, m, 14 + i % 9), D(60000 + 17000 * (i % 4)), CHANGAS)]
    _, vistos = _vivir(db, monkeypatch, cobros)
    enero = [r for dia, r in vistos if date(2027, 1, 10) <= dia <= date(2027, 1, 13)]
    assert enero
    for r in enero:
        assert CERO < r.ingreso_posible < MILLON / 2


def test_el_mensaje_no_promete_el_sueldo_que_viene(db, monkeypatch):  # noqa: F811
    p, vistos = _vivir(db, monkeypatch, _del_mes(CASOS[1]), hasta=date(2027, 2, 12))
    r = vistos[-1][1]
    assert not r.cobra_en_ciclo and r.cobros_en_ciclo == 0
    # Sigue diciendo cuándo es el próximo cobro, con su fecha
    assert r.proximo_ingreso is not None and r.proximo_ingreso >= date(2027, 3, 7)
    textos = str(textos_tarjeta(r)) + mensaje_wpp(r)
    assert "contando tu cobro" not in textos and "algo más" not in textos


def test_arranca_con_dolares_y_los_pesos_no_cambian(db, monkeypatch):  # noqa: F811
    """El sueldo en dólares arranca el mes: el trabajo en pesos se cuenta igual que siempre."""
    fijar_hoy(monkeypatch, ALTA)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    cuenta = p.cuenta
    usd = _cuenta(db, p.u, "Banco USD", Moneda.USD, CERO)
    db.commit()
    for f, _, _ in _del_mes(CASOS[0]):
        if f <= ALTA:
            p.cuenta = usd
            p.cobra((f, D("1000")), moneda=Moneda.USD)
            p.cuenta = cuenta
            p.cobra((f.replace(day=25), D("400000")), sub=CHANGAS)
    _elegir(db, p, dicho=[CobroDichoIn(forma="mes", regla="9", moneda="USD", arranca_mes=True)])
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    p.cuenta = usd
    p.cobra((date(2026, 12, 8), D("1000")), moneda=Moneda.USD)
    fijar_hoy(monkeypatch, hoy)
    mes_persona_service.revisar(db, p.u, hoy=hoy)
    db.expire_all()
    r = p.fin_de_mes(hoy)
    assert r.inicio_ciclo == date(2026, 12, 8)
    assert r.ingreso_esperado == D("400000")


@pytest.mark.parametrize("moneda", ["ARS", "USD"])
def test_el_aviso_te_faltan_cuenta_el_sueldo_el_dia_que_entra(db, monkeypatch, moneda):  # noqa: F811
    """Decisión del 28/12: si cobra antes de que venza, no avisa, aunque ese cobro abra el mes que viene."""
    fijar_hoy(monkeypatch, ALTA)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    if moneda == "USD":
        p.cuenta = _cuenta(db, p.u, "Banco USD", Moneda.USD, CERO)
        db.commit()
    monto = MILLON if moneda == "ARS" else D("1000")
    p.cobra(*[(f, monto) for f, _, _ in _del_mes([5] * 11) if f <= ALTA], moneda=Moneda(moneda))
    _elegir(db, p, dicho=[CobroDichoIn(forma="mes", regla="5", moneda=moneda, arranca_mes=True)])
    hoy, fin = date(2026, 12, 20), date(2027, 1, 4)
    fijar_hoy(monkeypatch, hoy)
    p.cobra((date(2026, 12, 5), monto), moneda=Moneda(moneda))
    mes_persona_service.revisar(db, p.u, hoy=hoy)
    db.expire_all()

    # El sueldo se espera el último día del mes, y ese día vence el alquiler
    disponible = fin_de_mes_service.calcular_disponible_libre
    esperados = fin_de_mes_service.cobros_pendientes_y_tapados
    cobro = fin_de_mes_service.cobros_pendientes

    def _con_alquiler(*args, **kw):
        res = disponible(*args, **kw)
        res[moneda.lower()].update(
            saldo_total=monto - 100, saldo_disponible=D("-100"),
            compromisos=[{"id": "x", "nombre": "Alquiler", "monto": monto, "fecha_cobro": fin.isoformat()}],
        )
        return res

    def _un_dia_antes(lista):
        return [replace(c, fecha=c.fecha - timedelta(days=1), atraso=0) for c in lista]

    def _pesos(*args, **kw):
        pendientes, tapados = esperados(*args, **kw)
        return _un_dia_antes(pendientes), tapados

    def _dolares(*args, **kw):
        args = (*args[:4], args[4] + timedelta(days=1), *args[5:])
        return _un_dia_antes(cobro(*args, **kw))

    monkeypatch.setattr(fin_de_mes_service, "calcular_disponible_libre", _con_alquiler)
    monkeypatch.setattr(fin_de_mes_service, "cobros_pendientes_y_tapados", _pesos)
    monkeypatch.setattr(fin_de_mes_service, "cobros_pendientes", _dolares)
    r = p.fin_de_mes(hoy)
    assert r.fin_ciclo == fin
    assert (r.cobros_ars if moneda == "ARS" else r.cobros_usd) == ((fin, monto),)
    assert r.ingreso_esperado == CERO and r.ingreso_posible == CERO
    assert aviso_fin_de_mes_service.avisos_que_corresponden(r, (moneda,), frozenset({moneda})) == []


def test_si_el_mes_termina_mucho_despues_el_cobro_se_cuenta(db, monkeypatch):  # noqa: F811
    """El día guardado no es el del cobro: el mes sigue hasta el 31 y el sueldo del 8 entra antes de ese fin."""
    p, _ = _vivir(db, monkeypatch, _del_mes([8] * 11), hasta=date(2027, 1, 20), cada=30)
    p.u.ciclo_tipo, p.u.ciclo_valor = "dia_fijo", "1"
    db.commit()
    r = p.fin_de_mes(date(2027, 1, 20))
    assert (r.fin_ciclo, r.ingreso_esperado) == (date(2027, 1, 31), CERO)
    hoy = date(2027, 2, 9)
    fijar_hoy(monkeypatch, hoy)
    p.cobra((date(2027, 2, 8), MILLON))
    mes_persona_service.revisar(db, p.u, hoy=hoy)
    p.u.ciclo_tipo, p.u.ciclo_valor = "dia_fijo", "20"
    db.commit()
    r = p.fin_de_mes(hoy)
    assert (r.fin_ciclo, r.ingreso_esperado) == (date(2027, 3, 19), MILLON)


def test_mes_fijo_no_cambia(db, monkeypatch):  # noqa: F811
    hoy = date(2027, 2, 15)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "9"))
    p.cobra(*[(f, m) for f, m, _ in _del_mes(CASOS[0])])
    r = p.fin_de_mes(hoy)
    assert r.ingreso_esperado == MILLON and r.ingreso_posible >= MILLON


def test_solo_lectura(db, monkeypatch):  # noqa: F811
    """Mirar fin de mes no guarda nada: ni lo aprendido ni comienzos de mes."""
    p, _ = _vivir(db, monkeypatch, _del_mes(CASOS[0]), hasta=date(2027, 1, 14), cada=30)
    db.commit()
    p.fin_de_mes(date(2027, 1, 14))
    assert not db.new and not db.dirty and not db.deleted
