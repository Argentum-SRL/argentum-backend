"""Pruebas S6, correcciones de la revisión: arrepentirse de "cuando cobro", deshacer y esperar un cobro."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto import RenovacionPresupuesto
from app.models.respuesta_cobro import RespuestaCobro
from app.models.usuario import CicloAjusteDireccion, CicloTipo
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, RespuestaPreguntaIn
from app.schemas.usuario import EditarCicloFinanciero
from app.services import cobros_persona_service, preguntas_cobro_service, usuario_service
from app.services.dashboard_service import get_ciclo_fechas
from app.services.fin_de_mes_textos import textos_tarjeta
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_mes_persona import MILLON, _inicios, feriados_fijos  # noqa: F401
from tests.test_mes_persona_plata import _crear_presupuesto, _periodos
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401


def _meses(u, hoy: date, cuantos: int = 8) -> list[tuple[date, date]]:
    salida, cursor = [], hoy
    for _ in range(cuantos):
        ini, fin = get_ciclo_fechas(u, cursor)
        salida.append((ini, fin))
        cursor = ini - timedelta(days=1)
    return salida


def _persona(db, mp, hoy, dia_cobro: int, fijo=("dia_fijo", "1", None)):  # noqa: F811
    fijar_hoy(mp, hoy)
    p = Persona(db, ciclo=(fijo[0], fijo[1]), direccion=fijo[2])
    p.cobra(*[(f, MILLON) for m in range(5, 13) if (f := date(2026, m, dia_cobro)) <= hoy])
    return p


def _presupuesto(db, p, hoy, nombre="Comida", **kw):  # noqa: F811
    """Presupuesto con el mes de hoy y los cuatro anteriores."""
    presu = _crear_presupuesto(db, p, nombre, **kw)
    for ini, fin in _meses(p.u, hoy)[1:5]:
        db.add(PeriodoPresupuesto(
            presupuesto_id=presu.id, fecha_inicio=ini, fecha_fin=fin, monto_limite=D("400000")
        ))
    db.commit()
    db.expire_all()
    return presu


def _foto(db, presu) -> list[tuple[date, date, D]]:  # noqa: F811
    db.expire_all()
    return sorted((x.fecha_inicio, x.fecha_fin, x.monto_limite) for x in _periodos(db, presu.id))


def _cuando_cobro(db, p, hoy):  # noqa: F811
    cobro = next(
        c for c in cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros if c.puede_arrancar
    )
    resp = cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.expire_all()
    return resp


def _siempre(db, p, tipo, valor, ajuste=None):  # noqa: F811
    usuario_service.actualizar_ciclo_financiero(
        db, p.u, EditarCicloFinanciero(
            ciclo_tipo=CicloTipo(tipo), ciclo_valor=valor,
            ciclo_ajuste_direccion=CicloAjusteDireccion(ajuste) if ajuste else None, mes="siempre",
        ),
    )
    db.expire_all()


# ---------------------------------------------------------------- 2. arrepentirse de "cuando cobro"


@pytest.mark.parametrize("hoy", [date(2026, 11, 2), date(2026, 11, 12), date(2026, 11, 25)])
@pytest.mark.parametrize("fijo", [
    ("dia_fijo", "1", None), ("dia_fijo", "10", "anterior"), ("dia_fijo", "28", "posterior"),
    ("dia_fijo", "31", None), ("regla", "ultimo_dia_habil", None),
])
@pytest.mark.parametrize("dia_cobro", [5, 20, 28])
def test_volver_al_dia_de_antes_deja_todo_como_estaba(db, monkeypatch, hoy, fijo, dia_cobro):  # noqa: F811
    p = _persona(db, monkeypatch, hoy, dia_cobro, fijo)
    presu = _presupuesto(db, p, hoy)
    meses, periodos = _meses(p.u, hoy), _foto(db, presu)

    _cuando_cobro(db, p, hoy)
    assert p.u.mes_modo == "cobro" and len(_inicios(db, p.u.id)) == 1
    _siempre(db, p, *fijo)

    assert _meses(p.u, hoy) == meses
    assert _foto(db, presu) == periodos
    assert _inicios(db, p.u.id) == [] and p.u.ciclo_anterior is None


def test_volver_conserva_el_tope_de_cada_mes(db, monkeypatch):  # noqa: F811
    """Subió el tope en noviembre: ni octubre ni septiembre cambian el suyo al ir y volver."""
    hoy = date(2026, 11, 2)
    p = _persona(db, monkeypatch, hoy, 5)
    presu = _presupuesto(db, p, hoy, monto=D("900000"))
    for per in _periodos(db, presu.id):
        if per.fecha_inicio == date(2026, 9, 1):
            per.monto_limite = D("300000")
    db.commit()
    antes = _foto(db, presu)
    assert [t for _, _, t in antes[-3:]] == [D("300000"), D("400000"), D("900000")]
    _cuando_cobro(db, p, hoy)
    _siempre(db, p, "dia_fijo", "1")
    assert _foto(db, presu) == antes


def test_volver_no_inventa_periodos_en_uno_que_renueva_la_persona(db, monkeypatch):  # noqa: F811
    hoy = date(2026, 11, 12)
    p = _persona(db, monkeypatch, hoy, 5)
    presu = _crear_presupuesto(db, p, "Ropa", renovacion=RenovacionPresupuesto.MANUAL)
    unico = _periodos(db, presu.id)[0]
    unico.fecha_inicio, unico.fecha_fin = date(2026, 7, 1), date(2026, 7, 31)
    db.commit()
    antes = _foto(db, presu)
    _cuando_cobro(db, p, hoy)
    _siempre(db, p, "dia_fijo", "1")
    assert _foto(db, presu) == antes


def test_si_elige_otro_dia_no_es_volver(db, monkeypatch):  # noqa: F811
    """Tenía el 5, cobra el 5 y ahora elige el 20: los meses de antes siguen arrancando el 5."""
    hoy = date(2026, 11, 12)
    p = _persona(db, monkeypatch, hoy, 5, ("dia_fijo", "5", None))
    _cuando_cobro(db, p, hoy)
    _siempre(db, p, "dia_fijo", "20")
    assert _inicios(db, p.u.id) == [(date(2026, 11, 5), "cobro")]


def test_si_ya_cerro_un_mes_los_cerrados_no_se_tocan(db, monkeypatch):  # noqa: F811
    hoy = date(2026, 11, 12)
    p = _persona(db, monkeypatch, hoy, 5)
    _cuando_cobro(db, p, hoy)
    despues = date(2026, 12, 10)
    fijar_hoy(monkeypatch, despues)
    p.cobra((date(2026, 12, 7), MILLON))
    cobros_persona_service.obtener_cobros(db, p.u, hoy=despues)
    from app.services import mes_persona_service

    mes_persona_service.revisar(db, p.u, hoy=despues, commit=True)
    db.expire_all()
    filas = _inicios(db, p.u.id)
    assert len(filas) == 2
    cerrado = get_ciclo_fechas(p.u, date(2026, 11, 20))
    _siempre(db, p, "dia_fijo", "1")
    assert _inicios(db, p.u.id) == filas
    assert get_ciclo_fechas(p.u, date(2026, 11, 20)) == cerrado


def test_volver_al_1_desde_cambiar_el_cobro_tambien_deja_como_estaba(db, monkeypatch):  # noqa: F811
    """Pasar el cobro a uno que no puede arrancar el mes lo deja en el 1: si era el 1, queda igual."""
    hoy = date(2026, 11, 12)
    p = _persona(db, monkeypatch, hoy, 5)
    presu = _presupuesto(db, p, hoy)
    meses, periodos = _meses(p.u, hoy), _foto(db, presu)
    resp = _cuando_cobro(db, p, hoy)
    arranca = next(c for c in resp.cobros if c.arranca_mes)
    cobros_persona_service.editar_cobro(
        db, p.u, arranca.id,
        CobroPatchRequest(forma="semana", dia_semana=4, arranca_mes=False, mes_dia=1), hoy=hoy,
    )
    db.expire_all()
    assert _meses(p.u, hoy) == meses
    assert _foto(db, presu) == periodos


@pytest.mark.parametrize("fijo,texto", [
    (("dia_fijo", "1", None), "El 1 de cada mes"),
    (("dia_fijo", "5", "anterior"), "El 5 o el día hábil anterior"),
    (("regla", "ultimo_dia_habil", None), "Último día hábil"),
])
def test_la_pantalla_sabe_que_dia_tenia_antes(db, monkeypatch, fijo, texto):  # noqa: F811
    hoy = date(2026, 11, 12)
    p = _persona(db, monkeypatch, hoy, 28 if fijo[0] == "regla" else 20, fijo)

    def dia():
        d = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).dia_siempre
        ajuste = d.ciclo_ajuste_direccion.value if d.ciclo_ajuste_direccion else None
        return (d.ciclo_tipo.value, d.ciclo_valor, ajuste), d.texto

    assert dia() == (fijo, texto)
    assert _cuando_cobro(db, p, hoy).dia_siempre.texto == texto
    assert p.u.ciclo_valor != fijo[1]
    assert dia() == (fijo, texto)
    _siempre(db, p, "dia_fijo", "15")
    assert dia() == (("dia_fijo", "15", None), "El 15 de cada mes")


# ---------------------------------------------------------------- 3. "Ya no lo cobro" y "Deshacer"


def _contestar(db, p, hoy, respuesta):  # noqa: F811
    preg = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=hoy)
    assert preg is not None
    return preguntas_cobro_service.responder(
        db, p.u, preg.id, RespuestaPreguntaIn(respuesta=respuesta), hoy=hoy
    )


@pytest.mark.parametrize("junto", [False, True])
def test_deshacer_el_ya_no_devuelve_el_cobro_a_fin_de_mes_y_la_pregunta(db, monkeypatch, junto):  # noqa: F811
    hoy = date(2026, 12, 8)
    p = _persona(db, monkeypatch, hoy, 5)
    from app.models.transaccion import Transaccion

    db.query(Transaccion).filter(
        Transaccion.usuario_id == p.u.id, Transaccion.fecha >= date(2026, 12, 1)
    ).delete()
    db.commit()
    if junto:
        p.cobra(*[(date(2026, m, 6), D("400000")) for m in range(5, 12)], sub="Bonos y extras")
        ids = [c.id for c in cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros]
        assert len(ids) == 2
        cobros_persona_service.juntar_cobros(db, p.u, ids, hoy=hoy)
    antes = p.fin_de_mes(hoy).ingreso_esperado
    assert antes == (D("1400000") if junto else MILLON)
    pregunta = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=hoy)

    terminado = _contestar(db, p, hoy, "ya_no").terminado
    db.expire_all()
    assert p.fin_de_mes(hoy).ingreso_esperado == 0

    cobros_persona_service.editar_cobro(
        db, p.u, terminado, CobroPatchRequest(estado="activo"), hoy=hoy
    )
    db.expire_all()
    assert p.fin_de_mes(hoy).ingreso_esperado == antes
    vuelve = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=hoy)
    assert (vuelve.texto, vuelve.detalle) == (pregunta.texto, pregunta.detalle)


def test_deshacer_no_borra_respuestas_de_otros_meses_ni_de_otro_cobro(db, monkeypatch):  # noqa: F811
    hoy = date(2026, 12, 8)
    p = _persona(db, monkeypatch, date(2026, 11, 20), 5)
    fijar_hoy(monkeypatch, hoy)
    preg = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=hoy)
    clave = db.get(RespuestaCobro, preg.id).clave
    viejo = clave[:-10] + "2026-10-05"
    otro = "ARS|||2026-12-05"
    from app.services.cobros_persona_datos_service import ahora_utc

    for cl, cuando in ((viejo, ahora_utc() - timedelta(days=60)), (otro, ahora_utc())):
        db.add(RespuestaCobro(
            usuario_id=p.u.id, tipo="cobro", clave=cl, respuesta="ya_no",
            preguntada_en=cuando, respondida_en=cuando,
        ))
    db.commit()
    terminado = _contestar(db, p, hoy, "ya_no").terminado
    cobros_persona_service.editar_cobro(
        db, p.u, terminado, CobroPatchRequest(estado="activo"), hoy=hoy
    )
    quedan = db.execute(
        select(RespuestaCobro.clave).where(
            RespuestaCobro.usuario_id == p.u.id, RespuestaCobro.respuesta == "ya_no"
        )
    ).scalars().all()
    assert sorted(quedan) == sorted([viejo, otro])


# ---------------------------------------------------------------- "Esperando tu cobro" sin sumarlo


def test_mientras_espera_dice_si_cuenta_el_cobro_o_no(db, monkeypatch):  # noqa: F811
    """Sueldo del 28/12 sin entrar: primero lo cuenta; cuando deja de sumarlo, lo dice."""
    alta = date(2026, 12, 10)
    p = _persona(db, monkeypatch, alta, 28)
    _cuando_cobro(db, p, alta)
    vistos = []
    for n in range(12):
        hoy = date(2026, 12, 30) + timedelta(days=n)
        fijar_hoy(monkeypatch, hoy)
        r = p.fin_de_mes(hoy)
        assert r.esperando_cobro
        # La tarjeta se arma con los números de verdad; solo se saltea el mínimo de historia
        tarjeta = textos_tarjeta(_completo(r))
        assert tarjeta["progreso_ciclo"]["etiqueta_der"] == "Esperando tu cobro"
        vistos.append((r.ingreso_esperado > 0, tarjeta["subtitulo"]))
    suma = {t for s, t in vistos if s}
    no_suma = {t for s, t in vistos if not s}
    assert suma == {
        "Es con lo que llegarías al 27/01, contando tu cobro del 28/12, que todavía no entró."
    }
    assert no_suma == {
        "Es con lo que llegarías al 27/01 sin contar tu cobro del 28/12, que todavía no entró."
    }


@pytest.mark.parametrize("respuesta", ["no_este_mes", "ya_no"])
def test_si_dijo_que_no_lo_cobra_no_habla_de_ese_cobro(db, monkeypatch, respuesta):  # noqa: F811
    alta = date(2026, 12, 10)
    p = _persona(db, monkeypatch, alta, 28)
    _cuando_cobro(db, p, alta)
    hoy = date(2027, 1, 2)
    fijar_hoy(monkeypatch, hoy)
    _contestar(db, p, hoy, respuesta)
    db.expire_all()
    r = p.fin_de_mes(hoy)
    assert r.cobro_sin_sumar is None
    assert "sin contar" not in textos_tarjeta(_completo(r))["subtitulo"]


def _completo(r):
    """Los mismos números con el estado 'completo', para leer los textos sin cargar meses de gastos."""
    datos = {n: getattr(r, n) for n in dir(r) if not n.startswith("_")}
    datos.update(estado="completo", rango_bajo=r.rango_bajo or D("0"), rango_alto=r.rango_alto or D("0"))
    return SimpleNamespace(**datos)


def test_agregar_un_cobro_no_mueve_nada_y_la_lista_trae_el_dia(db, monkeypatch):  # noqa: F811
    hoy = date(2026, 11, 12)
    p = _persona(db, monkeypatch, hoy, 5)
    meses = _meses(p.u, hoy)
    resp = cobros_persona_service.agregar_cobro(
        db, p.u, CobroDichoIn(forma="mes", regla="20"), hoy=hoy
    )
    assert resp.dia_siempre.texto == "El 1 de cada mes"
    assert _meses(p.u, hoy) == meses
