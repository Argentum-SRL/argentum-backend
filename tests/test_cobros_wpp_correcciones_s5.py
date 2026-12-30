# -*- coding: utf-8 -*-
"""Correcciones de la revisión de S5, con frases parecidas a las de la revisión."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.transaccion import MetodoPago, TipoTransaccion
from app.models.usuario import CicloTipo
from app.routers.whatsapp import extraccion_documento as extraccion
from app.routers.whatsapp.cobros_texto_wpp import leer_cobro, leer_monto_suelto
from app.routers.whatsapp.cobros_vocab_wpp import leer_forma
from app.routers.whatsapp_ia import _procesar_mensaje_whatsapp_background
from app.schemas.cobros import CobroDichoIn, CobrosFormaRequest
from app.schemas.transaccion import TransaccionCreate
from app.services import ai_service, cobros_persona_service, transaccion_service
from app.services.wpp_interactivos import armar_interactivo
from tests.test_cobros_wpp import (
    NADA,
    TEL,
    _cat_sub,
    _entorno_seguro,
    _enviar,
    _feriados_fijos,
    _ia,
    _preparar_sueldo_esperado,
    bot_fixture,
    db_fixture,
    fijar_hoy,
)
from tests.test_cobros_wpp_charlas import _ia_simple
from tests.test_cobros_wpp_revision_s5 import GASTO, HOY, _foto, _montos, _pie, _respondida

_ = (_entorno_seguro, _feriados_fijos, bot_fixture, db_fixture)
CUANTO = "¿Cuánto cobraste?"


def _guardar_cobros(db, usuario, *cobros, mes="siempre", hoy=HOY):
    cobros_persona_service.guardar_forma(
        db, usuario,
        CobrosFormaRequest(cobros=[CobroDichoIn(**c) for c in cobros], mes=mes), hoy=hoy,
    )


def _bien_escritos(bot):
    for t in bot["enviados"]:
        assert problemas_texto_wpp(t) == [], t


# ---------------------------------------------------------------- 1. una pregunta más nueva


@pytest.mark.parametrize("dicho", ["sí", "si", "dale", "ok"])
def test_1_el_si_es_de_la_foto(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _foto(monkeypatch)
    _enviar(TEL, dicho)
    assert 15000 in _montos(db, TipoTransaccion.EGRESO)
    assert _respondida(db) == []


@pytest.mark.parametrize("dicho", ["no", "nop", "todavía no", "aún no", "no todavía", "Todavia no."])
def test_1_el_no_es_de_la_foto(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _foto(monkeypatch)
    _enviar(TEL, dicho)
    assert _respondida(db) == []
    assert 15000 not in _montos(db, TipoTransaccion.EGRESO)


def test_1_foto_despues_de_cuanto_cobraste(db, bot, monkeypatch):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "sí")
    assert bot["enviados"][-1] == CUANTO
    ingresos = _montos(db, TipoTransaccion.INGRESO)
    _foto(monkeypatch)
    _enviar(TEL, "sí")
    assert 15000 in _montos(db, TipoTransaccion.EGRESO)
    assert _montos(db, TipoTransaccion.INGRESO) == ingresos


@pytest.mark.parametrize("pregunta", ["cobro el 20", "cambié de trabajo"])
def test_1_foto_despues_de_otra_pregunta_de_cobros(db, bot, monkeypatch, pregunta):
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=HOY)
    _enviar(TEL, pregunta)
    assert "?" in bot["enviados"][-1]
    _foto(monkeypatch)
    _enviar(TEL, "sí")
    assert 15000 in _montos(db, TipoTransaccion.EGRESO)
    cobros = cobros_persona_service.obtener_cobros(db, bot["usuario"], hoy=HOY).cobros
    assert [c.regla for c in cobros] == ["5"]


@pytest.mark.parametrize("dicho,esperado", [
    ("sí", CUANTO), ("todavía no", "Listo, no anoté nada."),
])
def test_1_un_saludo_en_el_medio_no_cambia_nada(db, bot, monkeypatch, dicho, esperado):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "hola")
    _enviar(TEL, dicho)
    assert bot["enviados"][-1].startswith(esperado)


def test_1_con_un_repetido_despues_todavia_no_no_contesta_el_sueldo(db, bot, monkeypatch):
    _pie(db, bot, monkeypatch)
    _ia(monkeypatch, deepcopy(GASTO))
    _enviar(TEL, "gasté 5000 en el kiosco con Santander")
    assert "?" in bot["enviados"][-1]
    _ia(monkeypatch, NADA)
    _enviar(TEL, "todavía no")
    assert _respondida(db) == []


def _factura(monkeypatch):
    lectura = extraccion.ResultadoExtraccion(
        documento_tipo="factura_servicio", billetera_texto=None, total_vistos=1,
        movimientos=[extraccion.MovimientoExtraido(
            fecha=HOY, monto=Decimal("45000"), moneda="ARS", descripcion="Edenor",
            categoria="Vivienda > Electricidad", sentido="egreso")],
        rendimientos=[], omitidos=[], vencimiento=date(2026, 12, 20), cuotas=[])
    entrada = "app.routers.whatsapp.etapa_entrada."
    monkeypatch.setattr(entrada + "_descargar_medio_meta", lambda _m: (b"f", "image/jpeg"))
    monkeypatch.setattr(entrada + "extraer_movimientos_de_imagen", lambda **_k: (lectura, None))
    _procesar_mensaje_whatsapp_background({
        "msg": {"id": uuid4().hex, "from": TEL, "type": "image",
                "image": {"id": "i", "mime_type": "image/jpeg", "caption": ""}},
        "wamid": uuid4().hex, "from_number": TEL, "msg_type": "image", "t_inicio": 0.0})


@pytest.mark.parametrize("dicho,esperado", [
    ("sí", "Listo, anoté $45.000"), ("no", "Listo, la guardé"), ("todavía no", ""),
])
def test_1_una_factura_despues_del_aviso(db, bot, monkeypatch, dicho, esperado):
    _pie(db, bot, monkeypatch)
    _factura(monkeypatch)
    assert "¿Ya la pagaste?" in bot["enviados"][-1]
    _enviar(TEL, dicho)
    assert bot["enviados"][-1].startswith(esperado)
    assert _respondida(db) == []


# ---------------------------------------------------------------- 2. alquiler y plan


@pytest.mark.parametrize("dicho", [
    "300 mil del alquiler", "300 lucas de alquiler", "si, 300 mil de alquiler", "300.000 alquiler",
    "alquiler, 300 mil", "$20.000 del plan", "20 mil el plan", "300 mil en alquiler",
])
def test_2_un_gasto_no_es_el_sueldo(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    antes = _montos(db, TipoTransaccion.INGRESO)
    _enviar(TEL, dicho)
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    assert _respondida(db) == []


def _alquiler_esperado(db, bot, monkeypatch):
    """Le pagan un alquiler el 5 de cada mes y el de diciembre no entró."""
    u = bot["usuario"]
    cat_id, sub_id = _cat_sub(db, "Inversiones", "Alquileres")
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    for mes in range(6, 12):
        transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(
            tipo=TipoTransaccion.INGRESO, monto=Decimal("300000"), moneda="ARS",
            fecha=date(2026, mes, 5), descripcion="Alquiler", categoria_id=cat_id,
            subcategoria_id=sub_id, billetera_id=bot["pesos"].id,
            metodo_pago=MetodoPago.TRANSFERENCIA))
    fijar_hoy(monkeypatch, HOY)


@pytest.mark.parametrize("dicho", ["300 mil de alquiler", "alquiler 300 mil", "300 mil", "si, 300 mil"])
def test_2_si_espera_un_alquiler_si_vale(db, bot, monkeypatch, dicho):
    _alquiler_esperado(db, bot, monkeypatch)
    _ia(monkeypatch, deepcopy(GASTO))
    _enviar(TEL, "gasté 5000 en el kiosco con Santander")
    assert "¿Ya cobraste?" in bot["enviados"][-1]
    _ia(monkeypatch, NADA)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1].startswith("Listo, anoté un ingreso de $300.000"), bot["enviados"][-1]
    assert "(Alquileres" in bot["enviados"][-1]
    assert _respondida(db) == ["si"]


# ---------------------------------------------------------------- 3. un día no es plata


@pytest.mark.parametrize("dicho", [
    "el 5", "si, el 5", "si el 5", "ya, el 5", "fue el 5", "cobré el 5", "me pagaron el 5",
    "me depositaron el 5", "el 5 cobré", "el día 5", "el cinco", "el 5 de este mes", "el 10",
    "si, el 10", "el diez", "el 10/12", "el 10 de diciembre", "si 10", "fueron 10",
])
def test_3_un_dia_despues_del_aviso_pregunta_cuanto(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    antes = _montos(db, TipoTransaccion.INGRESO)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == CUANTO
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    assert _respondida(db) == []


@pytest.mark.parametrize("dia,fecha", [("el 5", "5/12"), ("si, el 7", "ayer"), ("el 10", "")])
def test_3_el_dia_que_dijo_queda(db, bot, monkeypatch, dia, fecha):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, dia)
    _enviar(TEL, "900 mil")
    texto = bot["enviados"][-1]
    assert texto.startswith("Listo, anoté un ingreso de $900.000"), texto
    assert (fecha in texto) if fecha else ("(Sueldo)" in texto)


@pytest.mark.parametrize("dicho", ["el 5", "2", "1", "15", "el cinco", "fue el 5", "$10"])
def test_3_un_dia_en_lugar_del_monto(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "sí")
    antes = _montos(db, TipoTransaccion.INGRESO)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == CUANTO
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == "Listo, no lo anoto."
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    assert _respondida(db) == []


def test_3_todavia_no_en_lugar_del_monto(db, bot, monkeypatch):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "el 10")
    _enviar(TEL, "todavía no")
    assert bot["enviados"][-1].startswith("Listo, no anoté nada.\nCuando cobres")
    assert _respondida(db) == ["todavia_no"]


@pytest.mark.parametrize("pregunta,texto", [
    ("me dieron un vale", "¿De cuánto fue el vale?"), ("pedí un adelanto", "¿De cuánto fue el adelanto?"),
])
def test_3_un_dia_en_un_adelanto(db, bot, monkeypatch, pregunta, texto):
    _enviar(TEL, pregunta)
    assert bot["enviados"][-1] == texto
    _enviar(TEL, "el 5")
    assert bot["enviados"][-1] == texto


@pytest.mark.parametrize("dicho,monto", [
    ("50 dólares", ("50", "USD")), ("u$s 50", ("50", "USD")), ("50 usd", ("50", "USD")),
    ("2 lucas", ("2000", None)), ("1 palo", ("1000000", None)), ("10 mil", ("10000", None)),
    ("1,5 palos", ("1500000", None)), ("900", ("900", None)),
])
def test_3_montos_chicos_que_si_son_montos(dicho, monto):
    val, mon, _f = leer_monto_suelto(dicho, HOY)
    assert (val, mon) == (Decimal(monto[0]), monto[1])


# ---------------------------------------------------------------- 4. el mes se cambia con un sí


@pytest.mark.parametrize("dicho", [
    "¿el mes arranca cuando cobro?", "¿mi mes empieza cuando me pagan?", "el mes arranca el 1?",
    "¿arranca el 15?", "¿mi mes no arranca cuando cobro?", "mi mes arranca siempre el mismo día?",
])
def test_4_una_pregunta_no_cambia_el_mes(dicho):
    assert leer_cobro(dicho, HOY) is None


def _mes(db, u):
    db.expire_all()
    db.refresh(u)
    return u.mes_modo, u.ciclo_tipo, str(u.ciclo_valor)


@pytest.mark.parametrize("pedido", [
    "que mi mes arranque cuando cobro", "quiero que mi mes empiece cuando me pagan",
    "mi mes arranca cuando cobro", "arrancá mi mes cuando cobro",
])
@pytest.mark.parametrize("respuesta,queda", [("sí", "cobro"), ("no", "fijo"), ("gracias", "fijo")])
def test_4_arrancar_al_cobrar_pide_un_si(db, bot, monkeypatch, pedido, respuesta, queda):
    u = bot["usuario"]
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _guardar_cobros(db, u, dict(nombre="Sueldo", forma="mes", regla="5"))
    antes = _mes(db, u)
    _enviar(TEL, pedido)
    texto = bot["enviados"][-1]
    assert texto.startswith("Ahora tu mes arranca el ")
    assert texto.endswith("\n¿Querés que arranque cuando cobrás?")
    assert armar_interactivo(texto) is not None
    assert _mes(db, u) == antes
    _enviar(TEL, respuesta)
    # Con el sí queda también el día del cobro, como en el alta (S6)
    assert _mes(db, u) == (("cobro", CicloTipo.DIA_FIJO, "5") if queda == "cobro" else antes)
    if respuesta == "sí":
        assert bot["enviados"][-1] == "Listo, tu mes arranca cuando cobrás."
    if respuesta == "no":
        assert bot["enviados"][-1] == "Listo, lo dejo como estaba."
    _bien_escritos(bot)


@pytest.mark.parametrize("tipo,valor,ahora", [
    (CicloTipo.DIA_FIJO, "15", "el 15 de cada mes"),
    (CicloTipo.REGLA, "ultimo_dia_habil", "el último día hábil"),
])
@pytest.mark.parametrize("respuesta", ["sí", "no"])
def test_4_arrancar_siempre_un_dia_pide_un_si(db, bot, monkeypatch, tipo, valor, ahora, respuesta):
    u = bot["usuario"]
    u.ciclo_tipo, u.ciclo_valor, u.ciclo_ajuste_direccion = tipo, valor, None
    db.commit()
    antes = _mes(db, u)
    _enviar(TEL, "que mi mes arranque siempre el 1")
    assert bot["enviados"][-1] == (
        f"Ahora tu mes arranca {ahora}.\n¿Querés que arranque siempre el 1 de cada mes?"
    )
    assert _mes(db, u) == antes
    _enviar(TEL, respuesta)
    if respuesta == "sí":
        assert _mes(db, u) == ("fijo", CicloTipo.DIA_FIJO, "1")
        assert bot["enviados"][-1] == "Listo, tu mes arranca siempre el 1."
        _enviar(TEL, "que mi mes arranque siempre el 1")
        assert bot["enviados"][-1] == "Tu mes ya arranca siempre el 1 de cada mes."
    else:
        assert _mes(db, u) == antes
        assert bot["enviados"][-1] == "Listo, lo dejo como estaba."
    _bien_escritos(bot)


@pytest.mark.parametrize("respuesta,queda", [("dale", "fijo"), ("no", "cobro")])
def test_4_volver_al_mismo_dia_pide_un_si(db, bot, monkeypatch, respuesta, queda):
    u = bot["usuario"]
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _guardar_cobros(db, u, dict(nombre="Sueldo", forma="mes", regla="5"), mes="cuando_cobro")
    _enviar(TEL, "que arranque siempre el mismo día")
    texto = bot["enviados"][-1]
    assert texto.startswith("Ahora tu mes arranca cuando cobrás.\n¿Querés que arranque siempre el ")
    assert _mes(db, u)[0] == "cobro"
    _enviar(TEL, respuesta)
    assert _mes(db, u)[0] == queda
    if queda == "fijo":
        _enviar(TEL, "que arranque siempre el mismo día")
        assert bot["enviados"][-1].startswith("Tu mes ya arranca siempre el ")
    _bien_escritos(bot)


@pytest.mark.parametrize("respuesta,queda,cobros", [("sí", "fijo", 2), ("no", "cobro", 1)])
def test_4_dos_trabajos_que_no_arrancan_el_mes(db, bot, monkeypatch, respuesta, queda, cobros):
    u = bot["usuario"]
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _guardar_cobros(db, u, dict(nombre="Sueldo", forma="mes", regla="5"), mes="cuando_cobro")
    _enviar(TEL, "tengo dos trabajos, uno por día y el otro sin fecha fija")
    assert "\n¿Querés que arranque siempre el " in bot["enviados"][-1], bot["enviados"][-1]
    assert _mes(db, u)[0] == "cobro"
    _enviar(TEL, respuesta)
    assert _mes(db, u)[0] == queda
    assert len(cobros_persona_service.obtener_cobros(db, u, hoy=HOY).cobros) == cobros
    _bien_escritos(bot)


def test_4_un_cobro_nuevo_que_no_arranca_el_mes_avisa(db, bot, monkeypatch):
    u = bot["usuario"]
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _guardar_cobros(db, u, dict(nombre="Sueldo", forma="mes", regla="5"), mes="cuando_cobro")
    for dicho in ("ya no cobro más", "sí", "cobro los viernes"):
        _enviar(TEL, dicho)
    texto = bot["enviados"][-1]
    assert texto.startswith("Con eso tu mes va a arrancar siempre el ")
    assert texto.endswith("\n¿Cobrás todos los viernes?")
    assert _mes(db, u)[0] == "cobro"
    _enviar(TEL, "sí")
    assert _mes(db, u)[0] == "fijo"
    _bien_escritos(bot)


# ---------------------------------------------------------------- 5. otro cobro


@pytest.mark.parametrize("dicho,concepto", [
    ("300 mil del aguinaldo", "aguinaldo"), ("si, 300 mil de aguinaldo", "aguinaldo"),
    ("300 mil honorarios", "honorarios"), ("300 mil de honorarios", "honorarios"),
    ("300 mil de la jubi", "jubilación"), ("jubilación 300 mil", "jubilación"),
    ("300 mil de pensión", "pensión"), ("300 mil de la asignación", "asignación"),
    ("300 mil de la beca ayer", "beca"),
])
@pytest.mark.parametrize("antes_dijo_si", [False, True])
def test_5_otro_cobro_no_es_el_sueldo(db, bot, monkeypatch, dicho, concepto, antes_dijo_si):
    _pie(db, bot, monkeypatch)
    if antes_dijo_si:
        _enviar(TEL, "sí")
    oidos = []

    def _escucha(*args, **kwargs):
        oidos.append(next(x for x in [*args, *kwargs.values()] if isinstance(x, str)))
        return _ia_simple(*args, **kwargs)

    monkeypatch.setattr(ai_service, "procesar_mensaje", _escucha)
    _enviar(TEL, dicho)
    assert "si" not in _respondida(db)
    assert oidos and oidos[-1].startswith("cobré 300") and concepto in oidos[-1]


def test_5_alquiler_despues_de_cuanto_cobraste(db, bot, monkeypatch):
    """Ahí sí es un cobro, pero no el sueldo."""
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "sí")
    monkeypatch.setattr(ai_service, "procesar_mensaje", _ia_simple)
    _enviar(TEL, "300 mil de alquiler")
    assert bot["enviados"][-1].startswith("Listo, anoté un ingreso de $300.000")
    assert "si" not in _respondida(db)


@pytest.mark.parametrize("dicho", ["900 mil de sueldo", "900 mil del sueldo", "sueldo 900 mil",
                                   "900 mil de la quincena", "si, 900 mil", "900 mil en mp"])
def test_5_el_sueldo_sigue_valiendo(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1].startswith("Listo, anoté un ingreso de $900.000")
    assert _respondida(db) == ["si"]


# ---------------------------------------------------------------- lo chico


@pytest.mark.parametrize("dicho", [
    "me deben el alquiler", "no me pagaron el alquiler", "me deben el aguinaldo",
    "todavía no me pagaron el aguinaldo", "no cobré la jubilación", "no me depositaron la beca",
    "no me entró el alquiler", "me deben los honorarios",
])
@pytest.mark.parametrize("con_aviso", [False, True])
def test_chico_lo_que_le_deben_no_es_el_sueldo(db, bot, monkeypatch, dicho, con_aviso):
    if con_aviso:
        _pie(db, bot, monkeypatch)
    else:
        _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=HOY)
    _enviar(TEL, dicho)
    assert _respondida(db) == []
    assert bot["enviados"][-1].startswith("Listo, no anoté nada.")


@pytest.mark.parametrize("dicho", ["me deben el sueldo", "no me pagaron la quincena", "todavía no cobré"])
def test_chico_el_sueldo_que_le_deben_queda(db, bot, monkeypatch, dicho):
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=HOY)
    _enviar(TEL, dicho)
    assert _respondida(db) == ["todavia_no"]


@pytest.mark.parametrize("dicho", ["¿todavía no cobré?", "¿no me pagaron el sueldo?", "todavía no me pagaron?"])
def test_chico_preguntar_no_es_contestar(db, bot, monkeypatch, dicho):
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=HOY)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1].startswith("Tu cobro del 5/12 todavía no entró.")
    assert _respondida(db) == []


@pytest.mark.parametrize("dicho,texto", [
    ("cuando cobro el aguinaldo", "No tengo anotado cuándo cobrás el aguinaldo."),
    ("¿cuándo cobro la jubi?", "No tengo anotado cuándo cobrás la jubilación.\n"
                              "Contame, por ejemplo: _cobro la jubilación el 10_."),
    ("cuando me pagan los honorarios", "No tengo anotado cuándo cobrás los honorarios.\n"
                                       "Contame, por ejemplo: _cobro los honorarios el 10_."),
    ("cuando cobro el alquiler", "Cobrás el 10 de cada mes."),
    ("cuando me entra el alquiler", "Cobrás el 10 de cada mes."),
    ("cuando cobro el sueldo", "Tu cobro del 5/12 todavía no entró.\n"
                               "Cuando cobres, contame, así: _cobré 850 mil ayer_."),
    ("cuando cobro", "Tu cobro del 5/12 todavía no entró.\n"
                     "Cuando cobres, contame, así: _cobré 850 mil ayer_."),
])
def test_chico_cuando_cobro_cada_cosa(db, bot, monkeypatch, dicho, texto):
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=HOY)
    _guardar_cobros(db, bot["usuario"], dict(nombre="Sueldo", forma="mes", regla="5"),
                    dict(nombre="Alquiler", forma="mes", regla="10"))
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == texto
    _bien_escritos(bot)


def test_chico_cuando_cobro_un_alquiler_con_historia(db, bot, monkeypatch):
    _alquiler_esperado(db, bot, monkeypatch)
    for dicho in ("cuando cobro el alquiler", "cuándo cobro"):
        _enviar(TEL, dicho)
        assert bot["enviados"][-1].startswith("Tu cobro del 5/12 todavía no entró."), dicho
    _enviar(TEL, "cuando cobro la jubi")
    assert bot["enviados"][-1].startswith("No tengo anotado cuándo cobrás la jubilación.")


@pytest.mark.parametrize("dicho,regla", [
    ("cobro 1000 usd el 5", "5"), ("cobro en usd el 5", "5"), ("cobro el 5 en usd", "5"),
    ("cobro 1000 u$s el 5", "5"), ("cobro u$s 1000 el 5", "5"), ("cobro us$ 1000 el 5", "5"),
    ("cobro 1000 verdes el 5", "5"), ("cobro 1000 dolar el 5", "5"), ("cobro en verdes el 5", "5"),
    ("cobro 1000 dólares el 5", "5"), ("me pagan 1000 usd por mes", None),
    ("cobro el sueldo en usd el 5", "5"), ("cobro el 5 1000 usd", "5"),
])
def test_chico_dolares(dicho, regla):
    forma = leer_forma(dicho)
    assert (forma.moneda, forma.regla) == ("USD", regla)


@pytest.mark.parametrize("dicho,monto", [
    ("900", "$900"), ("si 900", "$900"), ("fueron 900", "$900"),
    ("si, 850", "$850"), ("900 de sueldo", "$900"), ("casi 900", "$900"),
])
def test_chico_tres_cifras_despues_del_aviso(db, bot, monkeypatch, dicho, monto):
    _pie(db, bot, monkeypatch)
    antes = _montos(db, TipoTransaccion.INGRESO)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == f"¿Anoto que cobraste {monto}?"
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    _enviar(TEL, "900 mil")
    assert bot["enviados"][-1].startswith("Listo, anoté un ingreso de $900.000")


@pytest.mark.parametrize("dicho", ["900 en el chino", "2", "10"])
def test_chico_un_numero_que_no_contesta_sigue_su_camino(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] != CUANTO
    assert _respondida(db) == []
