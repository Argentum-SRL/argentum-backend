"""Preguntas sobre cobros (S4): casos que aparecieron simulando personas día por día."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.models.ajuste_saldo import AjusteSaldo
from app.models.transaccion import Transaccion
from app.schemas.cobros import CobroDichoIn, CobrosFormaRequest, RespuestaPreguntaIn
from app.services import cobros_persona_service, mes_persona_service, preguntas_cobro_service
from app.services.cobros_esperados_service import cobros_pendientes_y_tapados
from app.services.dashboard_service import get_ciclo_fechas
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_mes_persona import feriados_fijos  # noqa: F401
from tests.test_preguntas_cobro import _alta_ingreso
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401

MILLON = D("1000000")
SUELDO = "Sueldo"
CHANGAS = "Freelance y changas"


def _persona(db, mp, dia=5, monto=MILLON, meses=range(7, 12), sub=SUELDO):  # noqa: F811
    p = Persona(db)
    _cobros(db, mp, p, dia, monto, meses, sub)
    return p


def _cobros(db, mp, p, dia, monto, meses=range(7, 12), sub=SUELDO):  # noqa: F811
    for mes in meses:
        _entra(db, mp, p, date(2026, mes, dia), monto, sub)


def _entra(db, mp, p, fecha, monto=MILLON, sub=SUELDO):  # noqa: F811
    fijar_hoy(mp, fecha)
    _alta_ingreso(db, p, fecha, D(monto), sub=sub)


def _dice(db, p, hoy, *cobros, mes="siempre"):  # noqa: F811
    cobros_persona_service.guardar_forma(
        db, p.u, CobrosFormaRequest(cobros=list(cobros), mes=mes), hoy=hoy
    )
    db.refresh(p.u)


def _pregunta(db, mp, p, hoy):  # noqa: F811
    fijar_hoy(mp, hoy)
    return preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=hoy)


def _contesta(db, mp, p, hoy, respuesta, marcados=()):  # noqa: F811
    pregunta = _pregunta(db, mp, p, hoy)
    assert pregunta is not None
    return preguntas_cobro_service.responder(
        db, p.u, pregunta.id,
        RespuestaPreguntaIn(respuesta=respuesta, marcados=list(marcados)), hoy=hoy,
    )


def _espera(db, mp, p, hoy, dias=25):  # noqa: F811
    """Lo que el motor espera desde hoy: [(fecha, monto)]."""
    fijar_hoy(mp, hoy)
    ingreso = obtener_ingreso_habitual(db, p.u, hoy=hoy, moneda="ARS")
    pendientes, _ = cobros_pendientes_y_tapados(
        db, p.u, ingreso, hoy, hoy + timedelta(days=dias), "ARS", con_estimados=True
    )
    return [(c.fecha, c.monto) for c in pendientes]


@pytest.mark.parametrize("dicho", [False, True])
def test_un_sueldo_tarde_no_tapa_el_del_mes_siguiente(db, monkeypatch, dicho):  # noqa: F811
    """El de diciembre entra el 30/12 (6 días antes del de enero): el de enero se espera igual."""
    p = _persona(db, monkeypatch)
    if dicho:
        _dice(db, p, date(2026, 11, 6), CobroDichoIn(forma="mes", regla="5"))
    _contesta(db, monkeypatch, p, date(2026, 12, 8), "todavia_no")
    _entra(db, monkeypatch, p, date(2026, 12, 30))

    assert _espera(db, monkeypatch, p, date(2026, 12, 30)) == [(date(2027, 1, 5), MILLON)]
    assert _espera(db, monkeypatch, p, date(2027, 1, 6)) == [(date(2027, 1, 5), MILLON)]
    pregunta = _pregunta(db, monkeypatch, p, date(2027, 1, 8))
    assert (pregunta.texto, pregunta.detalle) == ("¿Ya cobraste?", "Sueldo, esperado el 5/01.")


def test_todavia_no_y_no_entra_nunca_se_espera_uno_solo_y_se_vuelve_a_preguntar(
    db, monkeypatch  # noqa: F811
):
    """Más de un mes de espera: al llegar el de enero no se suman los dos, y se pregunta por ese."""
    p = _persona(db, monkeypatch)
    _dice(
        db, p, date(2026, 11, 6),
        CobroDichoIn(forma="mes", regla="5", arranca_mes=True), mes="cuando_cobro",
    )
    _contesta(db, monkeypatch, p, date(2026, 12, 8), "todavia_no")
    assert _espera(db, monkeypatch, p, date(2027, 1, 5), 9) == [(date(2027, 1, 5), MILLON)]
    assert p.esperado(date(2027, 1, 6)) == MILLON
    # 50 días sin cobrar: ya no está en la lista de lo aprendido, pero se la sigue contando
    q = _persona(db, monkeypatch)
    _contesta(db, monkeypatch, q, date(2026, 12, 8), "todavia_no")
    assert _pregunta(db, monkeypatch, q, date(2027, 1, 8)).detalle == "Sueldo, esperado el 5/01."
    _contesta(db, monkeypatch, q, date(2027, 1, 8), "ya_no")
    assert _espera(db, monkeypatch, q, date(2027, 1, 8), 40) == []


def test_el_mes_se_cierra_a_los_45_dias(db, monkeypatch):  # noqa: F811
    """El mes espera hasta el 19/1 (5/12 más 45 días) y después arranca el día de siempre."""
    p = _persona(db, monkeypatch)
    _dice(
        db, p, date(2026, 11, 6),
        CobroDichoIn(forma="mes", regla="5", arranca_mes=True), mes="cuando_cobro",
    )
    _contesta(db, monkeypatch, p, date(2026, 12, 8), "todavia_no")
    for hoy, comienzo in ((date(2027, 1, 19), date(2026, 11, 5)), (date(2027, 1, 20), date(2027, 1, 1))):
        fijar_hoy(monkeypatch, hoy)
        mes_persona_service.revisar(db, p.u, hoy=hoy)
        assert get_ciclo_fechas(p.u, hoy)[0] == comienzo


@pytest.mark.parametrize("dicho", [False, True])
def test_una_parte_y_el_resto_dias_despues_no_baja_lo_habitual(db, monkeypatch, dicho):  # noqa: F811
    """$400.000 el 8 y $600.000 el 20: el mes siguiente se espera $1.000.000, no $400.000."""
    p = _persona(db, monkeypatch)
    if dicho:
        _dice(db, p, date(2026, 11, 6), CobroDichoIn(forma="mes", regla="5"))
    _contesta(db, monkeypatch, p, date(2026, 12, 8), "una_parte")
    _entra(db, monkeypatch, p, date(2026, 12, 8), "400000")
    assert _espera(db, monkeypatch, p, date(2026, 12, 14), 9) == [(date(2026, 12, 5), D("600000"))]
    _entra(db, monkeypatch, p, date(2026, 12, 20), "600000")
    assert _espera(db, monkeypatch, p, date(2027, 1, 7), 9) == [(date(2027, 1, 5), MILLON)]


def test_dos_trabajos_en_la_misma_subcategoria_el_atrasado_entra_pegado_al_otro(
    db, monkeypatch  # noqa: F811
):
    """El de $1.000.000 del 5 entra el 22, después del de $300.000 del 20: no queda esperando."""
    p = _persona(db, monkeypatch)
    _cobros(db, monkeypatch, p, 20, "300000")
    _dice(
        db, p, date(2026, 11, 21),
        CobroDichoIn(forma="mes", regla="5"), CobroDichoIn(forma="mes", regla="20"),
    )
    _contesta(db, monkeypatch, p, date(2026, 12, 8), "todavia_no")
    _entra(db, monkeypatch, p, date(2026, 12, 20), "300000")
    assert (date(2026, 12, 5), MILLON) in _espera(db, monkeypatch, p, date(2026, 12, 20))
    _entra(db, monkeypatch, p, date(2026, 12, 22))
    assert _espera(db, monkeypatch, p, date(2026, 12, 22), 20) == [(date(2027, 1, 5), MILLON)]
    # Los dos juntos no son un aumento
    assert _pregunta(db, monkeypatch, p, date(2026, 12, 22)) is None


def test_borrar_y_editar_el_cobro_despues_de_contestar(db, monkeypatch):  # noqa: F811
    """Editarlo a casi todo lo que falta lo da por cobrado; pasarlo de mes lo vuelve a esperar."""
    p = _persona(db, monkeypatch)
    dia = date(2026, 12, 8)
    _contesta(db, monkeypatch, p, dia, "una_parte")
    _entra(db, monkeypatch, p, dia, "400000")
    cobro = db.query(Transaccion).filter_by(usuario_id=p.u.id, fecha=dia).one()
    cobro.monto = D("950000")
    db.commit()
    assert _espera(db, monkeypatch, p, dia, 9) == []
    cobro.fecha = date(2026, 11, 5)
    db.commit()
    assert _espera(db, monkeypatch, p, dia, 9) == [(date(2026, 12, 5), MILLON)]
    db.delete(cobro)
    db.commit()
    assert _espera(db, monkeypatch, p, dia, 9) == [(date(2026, 12, 5), MILLON)]


def test_marcado_como_cobrado_no_corta_los_meses_siguientes(db, monkeypatch):  # noqa: F811
    """Corrige el saldo y marca los dos: en enero se los vuelve a esperar y se pregunta."""
    p = _persona(db, monkeypatch, dia=1, monto=D("300000"))
    _cobros(db, monkeypatch, p, 5, "400000", sub=CHANGAS)
    dia = date(2026, 12, 7)
    db.add(AjusteSaldo(
        billetera_id=p.cuenta.id, monto=D("450000"), absorbido=D("0"),
        saldo_anterior=D("0"), saldo_declarado=D("450000"), fecha=dia,
    ))
    db.commit()
    pregunta = _pregunta(db, monkeypatch, p, dia)
    assert pregunta.texto == "¿Cuáles te entraron?" and len(pregunta.opciones) == 2
    _contesta(db, monkeypatch, p, dia, "marcados", [o.valor for o in pregunta.opciones])
    assert _espera(db, monkeypatch, p, dia, 20) == []
    assert _espera(db, monkeypatch, p, date(2027, 1, 8), 9) == [
        (date(2027, 1, 1), D("300000")), (date(2027, 1, 5), D("400000")),
    ]


def test_sin_fecha_fija_sin_decir_la_fuente_no_se_pregunta(db, monkeypatch):  # noqa: F811
    """Dijo "sin fecha fija": aunque la app haya aprendido un día, no se le pregunta."""
    p = _persona(db, monkeypatch, sub=CHANGAS)
    _cobros(db, monkeypatch, p, 20, "300000", sub=CHANGAS)
    assert _pregunta(db, monkeypatch, p, date(2026, 12, 8)) is not None
    _dice(db, p, date(2026, 12, 8), CobroDichoIn(forma="sin_fecha"))
    for dia in (8, 12, 25):
        assert _pregunta(db, monkeypatch, p, date(2026, 12, dia)) is None


def test_lo_que_no_marco_se_sigue_esperando_aunque_la_plata_del_saldo_alcance(
    db, monkeypatch  # noqa: F811
):
    """Corrigió el saldo en $450.000 y marcó solo el de $300.000: el de $400.000 no se da por cobrado."""
    p = _persona(db, monkeypatch, dia=1, monto=D("300000"))
    _cobros(db, monkeypatch, p, 5, "400000", sub=CHANGAS)
    dia = date(2026, 12, 7)
    db.add(AjusteSaldo(
        billetera_id=p.cuenta.id, monto=D("450000"), absorbido=D("0"),
        saldo_anterior=D("0"), saldo_declarado=D("450000"), fecha=dia,
    ))
    db.commit()
    primera = _pregunta(db, monkeypatch, p, dia).opciones[0]
    _contesta(db, monkeypatch, p, dia, "marcados", [primera.valor])
    assert _espera(db, monkeypatch, p, dia, 20) == [(date(2026, 12, 5), D("400000"))]


def test_todavia_no_y_entra_una_parte_no_baja_lo_habitual(db, monkeypatch):  # noqa: F811
    """Dos trabajos: del de $1.000.000 entran $400.000 el 13. Faltan $600.000 y enero sigue entero."""
    p = _persona(db, monkeypatch)
    _cobros(db, monkeypatch, p, 20, "300000")
    _dice(
        db, p, date(2026, 11, 21),
        CobroDichoIn(forma="mes", regla="5"), CobroDichoIn(forma="mes", regla="20"),
    )
    _contesta(db, monkeypatch, p, date(2026, 12, 8), "todavia_no")
    _entra(db, monkeypatch, p, date(2026, 12, 10), "400000")
    espera = _espera(db, monkeypatch, p, date(2026, 12, 14), 25)
    assert espera == [
        (date(2026, 12, 5), D("600000")),
        (date(2026, 12, 20), D("300000")),
        (date(2027, 1, 5), MILLON),
    ]


def test_la_segunda_respuesta_a_la_misma_pregunta_no_cambia_nada(db, monkeypatch):  # noqa: F811
    """Dos toques seguidos con respuestas distintas: vale la primera."""
    p = _persona(db, monkeypatch)
    dia = date(2026, 12, 8)
    pregunta = _pregunta(db, monkeypatch, p, dia)
    for respuesta in ("todavia_no", "ya_no", "no_este_mes"):
        preguntas_cobro_service.responder(
            db, p.u, pregunta.id, RespuestaPreguntaIn(respuesta=respuesta), hoy=dia
        )
    assert _espera(db, monkeypatch, p, dia, 9) == [(date(2026, 12, 5), MILLON)]
    assert _pregunta(db, monkeypatch, p, date(2026, 12, 11)) is not None


def test_cuales_te_entraron_con_tres_cobros(db, monkeypatch):  # noqa: F811
    """Tres cobros de la misma semana: marca uno y los otros dos se siguen esperando."""
    p = _persona(db, monkeypatch, dia=1, monto=D("300000"))
    _cobros(db, monkeypatch, p, 3, "200000", sub="Bonos y extras")
    _cobros(db, monkeypatch, p, 5, "400000", sub=CHANGAS)
    dia = date(2026, 12, 7)
    db.add(AjusteSaldo(
        billetera_id=p.cuenta.id, monto=D("400000"), absorbido=D("0"),
        saldo_anterior=D("0"), saldo_declarado=D("400000"), fecha=dia,
    ))
    db.commit()
    pregunta = _pregunta(db, monkeypatch, p, dia)
    assert [o.texto for o in pregunta.opciones] == [
        "Sueldo, 1/12: $300.000", "Bonos y extras, 3/12: $200.000",
        "Freelance y changas, 5/12: $400.000",
    ]
    _contesta(db, monkeypatch, p, dia, "marcados", [pregunta.opciones[2].valor])
    assert _espera(db, monkeypatch, p, dia, 20) == [
        (date(2026, 12, 1), D("300000")), (date(2026, 12, 3), D("200000")),
    ]
