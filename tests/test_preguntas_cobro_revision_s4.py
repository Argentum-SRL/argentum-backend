"""Los tres arreglos de la revisión de S4 en las preguntas sobre cobros."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.models.respuesta_cobro import RespuestaCobro
from app.schemas.cobros import RespuestaPreguntaIn
from app.services import cobros_persona_service, preguntas_cobro_service
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_mes_persona import feriados_fijos  # noqa: F401
from tests.test_preguntas_cobro import _alta_ingreso, _saldos_y_txs
from tests.test_preguntas_cobro_casos import (
    CHANGAS,
    MILLON,
    _contesta,
    _entra,
    _espera,
    _persona,
    _pregunta,
)
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401


@pytest.mark.parametrize("contesto", [None, "no_este_mes", "todavia_no", "si"])
def test_dos_sueldos_pegados_no_son_un_aumento(db, monkeypatch, contesto):  # noqa: F811
    """El de diciembre entra el 30/12 y el de enero el 5/1: no pregunta si cobra el doble."""
    p = _persona(db, monkeypatch)
    if contesto:
        _contesta(db, monkeypatch, p, date(2026, 12, 13), contesto)
    _entra(db, monkeypatch, p, date(2026, 12, 30))
    _entra(db, monkeypatch, p, date(2027, 1, 5))
    for hoy in (date(2027, 1, 5), date(2027, 1, 6), date(2027, 1, 12)):
        assert _pregunta(db, monkeypatch, p, hoy) is None
    assert _espera(db, monkeypatch, p, date(2027, 2, 3), dias=20) == [
        (date(2027, 2, 5), MILLON)
    ]


def test_un_aumento_de_verdad_se_sigue_preguntando(db, monkeypatch):  # noqa: F811
    """Un solo cobro del doble sí se pregunta: el arreglo no apaga la pregunta."""
    p = _persona(db, monkeypatch, meses=range(5, 11))
    _entra(db, monkeypatch, p, date(2026, 11, 5), MILLON * 2)
    pregunta = _pregunta(db, monkeypatch, p, date(2026, 11, 6))
    assert pregunta is not None and pregunta.tipo == "cambio_monto"


# (fecha, monto): changas en cualquier día, la persona de la revisión
CHANGAS_SUELTAS = (
    (date(2026, 5, 14), 231000), (date(2026, 6, 16), 85000), (date(2026, 7, 7), 150000),
    (date(2026, 7, 18), 179000), (date(2026, 8, 1), 196000), (date(2026, 8, 23), 93000),
    (date(2026, 9, 8), 231000), (date(2026, 9, 24), 153000), (date(2026, 10, 24), 185000),
    (date(2026, 11, 8), 234000), (date(2026, 12, 8), 153000),
)
ENTRE_EL_28_Y_EL_3 = (
    (date(2026, 7, 30), 1000000), (date(2026, 9, 2), 1000000), (date(2026, 9, 30), 1000000),
    (date(2026, 11, 2), 1000000), (date(2026, 12, 2), 1000000),
)


def _tipos_que_ve(db, mp, cobros, sub, dias=75) -> set[str]:  # noqa: F811
    """Qué preguntas ve, día por día, quien cobró en esas fechas."""
    fijar_hoy(mp, date(2026, 10, 1))
    p = Persona(db)
    vistos: set[str] = set()
    for f, monto in cobros:
        if f <= date(2026, 10, 1):
            _alta_ingreso(db, p, f, D(monto), sub=sub)
    for k in range(1, dias):
        hoy = date(2026, 10, 1) + timedelta(days=k)
        for f, monto in cobros:
            if f == hoy:
                _entra(db, mp, p, f, monto, sub)
        pregunta = _pregunta(db, mp, p, hoy)
        if pregunta is not None:
            vistos.add(pregunta.tipo)
    return vistos


def test_ofrecer_que_el_mes_arranque_al_cobrar_solo_a_quien_tiene_fecha(db, monkeypatch):  # noqa: F811
    """Changas en cualquier fecha: no se lo ofrece. Entre el 28 y el 3: sí."""
    assert "ofrecer_modo" not in _tipos_que_ve(db, monkeypatch, CHANGAS_SUELTAS, CHANGAS)
    assert "ofrecer_modo" in _tipos_que_ve(db, monkeypatch, ENTRE_EL_28_Y_EL_3, "Sueldo")


@pytest.mark.parametrize("dias_despues", [0, 1, 3])
def test_la_segunda_pregunta_vale_aunque_se_conteste_otro_dia(db, monkeypatch, dias_despues):  # noqa: F811
    """Ve la segunda pregunta el 17 y toca 'Ya no lo cobro' el 18: queda guardado."""
    p = _persona(db, monkeypatch)
    _contesta(db, monkeypatch, p, date(2026, 12, 13), "todavia_no")
    visto = date(2026, 12, 17)
    segunda = _pregunta(db, monkeypatch, p, visto)
    assert segunda is not None and segunda.tipo == "cobro"
    antes = _saldos_y_txs(db, p.u.id)

    hoy = visto + timedelta(days=dias_despues)
    fijar_hoy(monkeypatch, hoy)
    preguntas_cobro_service.responder(
        db, p.u, segunda.id, RespuestaPreguntaIn(respuesta="ya_no"), hoy=hoy
    )
    assert db.get(RespuestaCobro, segunda.id).respuesta == "ya_no"
    lista = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    assert len(lista.terminados) == 1
    assert _espera(db, monkeypatch, p, hoy) == []
    assert _saldos_y_txs(db, p.u.id) == antes


def test_la_segunda_pregunta_con_si_al_dia_siguiente_abre_el_alta(db, monkeypatch):  # noqa: F811
    """'Sí, anotarlo' al día siguiente abre el alta, y la pregunta no vuelve a salir."""
    p = _persona(db, monkeypatch)
    _contesta(db, monkeypatch, p, date(2026, 12, 13), "todavia_no")
    segunda = _pregunta(db, monkeypatch, p, date(2026, 12, 17))
    hoy = date(2026, 12, 18)
    assert _pregunta(db, monkeypatch, p, hoy) is None  # se muestra un solo día
    salida = preguntas_cobro_service.responder(
        db, p.u, segunda.id, RespuestaPreguntaIn(respuesta="si"), hoy=hoy
    )
    assert salida.alta is not None and salida.alta.fecha == date(2026, 12, 5)
    assert _pregunta(db, monkeypatch, p, date(2026, 12, 19)) is None
