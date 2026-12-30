# -*- coding: utf-8 -*-
"""S7: quien no sabe qué día cobra y arranca el mes al cobrar. La app aprende el día y el mes termina ahí."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, CobrosFormaRequest
from app.services import cobros_persona_service, mes_persona_service
from app.services.dashboard_service import get_ciclo_fechas
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_cobros_s6_correcciones import _foto, _meses, _persona, _presupuesto, _siempre
from tests.test_mes_persona import MILLON, _inicios, feriados_fijos  # noqa: F401
from tests.test_mes_persona_bordes import Caso
from tests.test_mes_persona_plata import _crear_presupuesto, _periodos
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401

NO_SE = CobroDichoIn(forma="mes", arranca_mes=True)
QUINCENA_NO_SE = CobroDichoIn(forma="quincena", arranca_mes=True)
EL_10 = [date(2026, m, 10) for m in range(7, 13)]


def _vivir(caso: Caso, cobros: dict[date, D], desde: date, hasta: date, sub: str = "Sueldo"):
    """Vive día por día; devuelve {día: (inicio, fin) que se ve} y revisa que no haya huecos."""
    vistos, dia = {}, desde
    while dia <= hasta:
        ini, fin = caso.dia(dia, *([cobros[dia]] if dia in cobros else []), sub=sub)
        assert ini <= dia <= fin
        assert get_ciclo_fechas(caso.p.u, ini - timedelta(days=1))[1] == ini - timedelta(days=1)
        vistos[dia] = (ini, fin)
        dia += timedelta(days=1)
    return vistos


def _dia(p) -> tuple[str, str, str | None]:
    a = p.u.ciclo_ajuste_direccion
    return p.u.ciclo_tipo.value, p.u.ciclo_valor, a.value if a else None


def _alta(db, monkeypatch, *formas, siempre="1"):  # noqa: F811
    return Caso(db, monkeypatch, date(2026, 7, 1), [], forma=list(formas), siempre=siempre)


def test_no_sabe_el_dia_y_cobra_el_10_el_mes_va_de_cobro_a_cobro(db, monkeypatch):  # noqa: F811
    caso = _alta(db, monkeypatch, NO_SE)
    vistos = _vivir(caso, {f: MILLON for f in EL_10}, date(2026, 7, 1), date(2026, 12, 20))
    assert vistos[date(2026, 10, 20)] == (date(2026, 10, 10), date(2026, 11, 9))
    assert vistos[date(2026, 11, 30)] == (date(2026, 11, 10), date(2026, 12, 9))
    assert _dia(caso.p)[:2] == ("dia_fijo", "10")
    fdm = caso.p.fin_de_mes(date(2026, 12, 20))
    assert fdm.fin_ciclo == date(2027, 1, 9) and fdm.ingreso_esperado == D("0")


@pytest.mark.parametrize("dias", [(10, 8, 12, 9, 11, 10), (8, 12, 8, 12, 8, 12), (3, 7, 10, 5, 8, 4)])
def test_el_dia_se_mueve_y_el_fin_del_mes_en_curso_no_salta(db, monkeypatch, dias):  # noqa: F811
    """Cobra un día distinto cada mes, más un pago chico a mitad de mes: el fin queda quieto."""
    caso = _alta(db, monkeypatch, NO_SE)
    cobros = {date(2026, m, d): MILLON for m, d in zip(range(7, 13), dias)}
    cobros |= {date(2026, m, 22): D("90000") for m in range(9, 13)}
    vistos = _vivir(caso, cobros, date(2026, 7, 1), date(2026, 12, 28))
    # Desde el tercer cobro: mientras no llega el día en que termina, siempre se ve el mismo fin.
    fines: dict[date, set[date]] = {}
    for dia, (ini, fin) in vistos.items():
        if dia >= date(2026, 9, 12) and fin > dia:
            fines.setdefault(ini, set()).add(fin)
    assert fines and all(len(f) == 1 for f in fines.values()), fines
    for ini, (fin,) in fines.items():
        assert 24 <= (fin - ini).days + 1 <= 38


@pytest.mark.parametrize("fechas,dia", [
    ([date(2026, 7, 31), date(2026, 8, 31), date(2026, 9, 30), date(2026, 10, 30), date(2026, 11, 30)],
     ("regla", "ultimo_dia_habil", None)),
    ([date(2026, 7, 8), date(2026, 8, 14), date(2026, 9, 9), date(2026, 10, 15), date(2026, 11, 8)], None),
])
def test_ultimo_dia_habil_y_rango(db, monkeypatch, fechas, dia):  # noqa: F811
    caso = _alta(db, monkeypatch, NO_SE)
    vistos = _vivir(caso, {f: MILLON for f in fechas}, date(2026, 7, 1), date(2026, 12, 3))
    if dia is not None:
        assert _dia(caso.p) == dia
        assert vistos[date(2026, 12, 3)] == (date(2026, 11, 30), date(2026, 12, 30))
    else:
        assert 8 <= int(caso.p.u.ciclo_valor) <= 15
        ini, fin = vistos[date(2026, 11, 20)]
        assert ini == date(2026, 11, 8) and date(2026, 12, 7) <= fin <= date(2026, 12, 14)


def test_todavia_no_aprendio_nada_queda_como_hoy(db, monkeypatch):  # noqa: F811
    caso = _alta(db, monkeypatch, NO_SE)
    vistos = _vivir(caso, {date(2026, 7, 10): MILLON}, date(2026, 7, 1), date(2026, 7, 31))
    assert _dia(caso.p) == ("dia_fijo", "1", None) and caso.p.u.ciclo_anterior is None
    assert vistos[date(2026, 7, 31)] == vistos[date(2026, 7, 15)] == (date(2026, 7, 1), date(2026, 7, 31))
    assert {origen for _, origen in caso.filas()} == {"siempre"}


def _cobro_que_arranca(db, p, hoy):  # noqa: F811
    return next(
        c for c in cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros if c.arranca_mes
    )


def test_despues_dice_el_dia_y_gana_lo_que_dijo(db, monkeypatch):  # noqa: F811
    caso = _alta(db, monkeypatch, NO_SE)
    _vivir(caso, {f: MILLON for f in EL_10[:4]}, date(2026, 7, 1), date(2026, 10, 20))
    hoy, p = date(2026, 10, 20), caso.p
    cobros_persona_service.editar_cobro(
        db, p.u, _cobro_que_arranca(db, p, hoy).id, CobroPatchRequest(forma="mes", regla="15"), hoy=hoy
    )
    db.expire_all()
    assert _dia(p) == ("dia_fijo", "15", None)
    vistos = _vivir(
        caso, {EL_10[4]: MILLON, EL_10[5]: MILLON}, date(2026, 10, 21), date(2026, 12, 20)
    )
    # Sigue cobrando el 10: el mes arranca ese día y el día dicho no se toca.
    assert _dia(p) == ("dia_fijo", "15", None)
    assert vistos[date(2026, 12, 20)] == (date(2026, 12, 10), date(2027, 1, 14))


def test_cambia_de_cobro_y_vuelve_a_mes_fijo_sin_mover_los_cerrados(db, monkeypatch):  # noqa: F811
    caso = _alta(db, monkeypatch, NO_SE)
    _vivir(caso, {f: MILLON for f in EL_10[:4]}, date(2026, 7, 1), date(2026, 10, 20))
    hoy, p = date(2026, 10, 20), caso.p
    cerrados = _meses(p.u, date(2026, 10, 9), 4)
    cobros_persona_service.guardar_forma(db, p.u, CobrosFormaRequest(
        cobros=[CobroDichoIn(nombre="Otro", forma="mes", regla="20", arranca_mes=True)],
        mes="cuando_cobro",
    ), hoy=hoy)
    db.expire_all()
    assert _dia(p) == ("dia_fijo", "20", None)
    assert _meses(p.u, date(2026, 10, 9), 4) == cerrados
    _siempre(db, p, "dia_fijo", "1")
    assert _dia(p) == ("dia_fijo", "1", None)
    assert _meses(p.u, date(2026, 10, 9), 4) == cerrados


@pytest.mark.parametrize("hoy", [date(2026, 11, 2), date(2026, 11, 12), date(2026, 11, 25)])
@pytest.mark.parametrize("fijo", [
    ("dia_fijo", "1", None), ("dia_fijo", "10", "anterior"), ("dia_fijo", "28", "posterior"),
    ("dia_fijo", "31", None), ("regla", "ultimo_dia_habil", None),
])
@pytest.mark.parametrize("dia_cobro", [5, 20, 28])
def test_no_se_en_perfil_y_volver_deja_todo_como_estaba(db, monkeypatch, hoy, fijo, dia_cobro):  # noqa: F811
    """La grilla de S6, eligiendo "No sé" cuando la app ya sabe el día: guarda ese día y se puede volver."""
    p = _persona(db, monkeypatch, hoy, dia_cobro, fijo)
    presu = _presupuesto(db, p, hoy)
    meses, periodos = _meses(p.u, hoy), _foto(db, presu)
    cobros_persona_service.guardar_forma(
        db, p.u, CobrosFormaRequest(cobros=[NO_SE], mes="cuando_cobro"), hoy=hoy
    )
    db.expire_all()
    assert p.u.mes_modo == "cobro" and len(_inicios(db, p.u.id)) == 1
    assert _dia(p)[:2] == ("dia_fijo", str(dia_cobro))
    _siempre(db, p, *fijo)
    assert _meses(p.u, hoy) == meses
    assert _foto(db, presu) == periodos
    assert _inicios(db, p.u.id) == [] and p.u.ciclo_anterior is None


def test_por_quincena_sin_saber_los_dias(db, monkeypatch):  # noqa: F811
    """Cobra el 15 y a fin de mes: un mes por vez, de un 15 al otro. Antes de saberlo dice "Por quincena"."""
    caso = _alta(db, monkeypatch, QUINCENA_NO_SE)
    fechas = [f for m, u in ((7, 31), (8, 31), (9, 30), (10, 30), (11, 30))
              for f in (date(2026, m, 15), date(2026, m, u))]
    p, textos = caso.p, set()
    for hasta in (date(2026, 7, 31), date(2026, 8, 31), date(2026, 9, 30)):
        _vivir(caso, {f: MILLON for f in fechas}, hasta.replace(day=1), hasta)
        textos.add(_cobro_que_arranca(db, p, hasta).texto)
    assert "Sin fecha fija" not in textos
    vistos = _vivir(caso, {f: MILLON for f in fechas}, date(2026, 10, 1), date(2026, 12, 10))
    assert _dia(p)[:2] == ("dia_fijo", "15")
    assert vistos[date(2026, 10, 20)] == vistos[date(2026, 10, 31)] == (date(2026, 10, 15), date(2026, 11, 14))
    assert vistos[date(2026, 12, 5)] == (date(2026, 11, 15), date(2026, 12, 14))


def test_dos_trabajos_y_no_sabe_el_dia_del_que_arranca(db, monkeypatch):  # noqa: F811
    """El sueldo (no sabe, cae el 10) arranca el mes; las clases del 25 entra en el medio y no mueve nada."""
    caso = _alta(
        db, monkeypatch,
        CobroDichoIn(nombre="Sueldo", forma="mes", arranca_mes=True),
        CobroDichoIn(nombre="Clases", forma="mes", regla="25"),
    )
    vistos, dia = {}, date(2026, 7, 1)
    while dia <= date(2026, 12, 20):
        if dia.day == 25:
            fijar_hoy(monkeypatch, dia)
            caso.p.cobra((dia, D("400000")), sub="Freelance y changas")
        vistos[dia] = caso.dia(dia, *([MILLON] if dia.day == 10 else []))
        dia += timedelta(days=1)
    assert _dia(caso.p)[:2] == ("dia_fijo", "10")
    assert vistos[date(2026, 11, 30)] == (date(2026, 11, 10), date(2026, 12, 9))
    assert vistos[date(2026, 10, 24)] == vistos[date(2026, 10, 26)] == (date(2026, 10, 10), date(2026, 11, 9))


@pytest.mark.parametrize("dias", [(10, 10, 10, 10, 10, 10), (10, 8, 12, 9, 11, 10), (28, 30, 28, 30, 27, 30)])
def test_cerrados_y_presupuestos_quietos_y_sin_huecos(db, monkeypatch, dias):  # noqa: F811
    """Un mes cerrado que ya dejó de ser el último no cambia más, y el presupuesto va pegado al mes."""
    caso = _alta(db, monkeypatch, NO_SE)
    p = caso.p
    presu = _crear_presupuesto(db, p, "Comida")
    cobros = {date(2026, m, d): MILLON for m, d in zip(range(7, 13), dias)}
    cerrado_desde: dict[date, tuple[date, date]] = {}
    dia = date(2026, 7, 1)
    while dia <= date(2026, 12, 31):
        ini, _fin = _vivir(caso, cobros, dia, dia)[dia]
        # Dos meses para atrás del que corre: así como se vio la primera vez, queda.
        prev = get_ciclo_fechas(p.u, ini - timedelta(days=1))
        viejo = get_ciclo_fechas(p.u, prev[0] - timedelta(days=1))
        if viejo[0] >= date(2026, 9, 1):
            assert cerrado_desde.setdefault(viejo[0], viejo) == viejo
        dia += timedelta(days=1)
    db.expire_all()
    periodos: list[PeriodoPresupuesto] = sorted(_periodos(db, presu.id), key=lambda x: x.fecha_inicio)
    for a, b in zip(periodos, periodos[1:]):
        assert b.fecha_inicio == a.fecha_fin + timedelta(days=1), [(x.fecha_inicio, x.fecha_fin) for x in periodos]
    ini, fin = get_ciclo_fechas(p.u, date(2026, 12, 31))
    assert (periodos[-1].fecha_inicio, periodos[-1].fecha_fin) == (ini, fin)


@pytest.mark.parametrize("dia_cobro,siempre", [(20, "1"), (5, "20"), (28, "10")])
def test_la_vista_previa_es_el_mes_que_queda(db, monkeypatch, dia_cobro, siempre):  # noqa: F811
    hoy = date(2026, 11, 29)
    p = _persona(db, monkeypatch, hoy, dia_cobro, ("dia_fijo", siempre, None))
    cobro = next(
        c for c in cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros if c.puede_arrancar
    )
    previa = mes_persona_service.preview_mes(db, p.u, cobro.id, hoy=hoy)
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.expire_all()
    assert previa == get_ciclo_fechas(p.u, hoy)
