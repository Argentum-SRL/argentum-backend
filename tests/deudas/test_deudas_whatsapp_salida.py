# -*- coding: utf-8 -*-
"""
7.1 T8b: para salir de las deudas por WhatsApp, sin IA y con los mismos servicios que la web.

Plan para salir, "si pongo X más por mes", "me faltan X, ¿qué me conviene?", "¿qué pasa si no
pago?" y lo que falta en pesos de hoy. Nada de esto escribe en las deudas ni deja preguntas
abiertas. Escenario de V4a; los mensajes se leen completos, como salen del buzón.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.conversacion_wpp import ConversacionWpp
from app.models.tools import IPCCache
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.routers.whatsapp import deudas_salida_wpp
from app.routers.whatsapp.deudas_salida_wpp import TEXTO_QUE_PASA, plazo_cercano
from app.routers.whatsapp.deudas_texto_salida_wpp import leer_salida
from app.routers.whatsapp.deudas_texto_wpp import leer_pedido
from app.services import whatsapp_service
from app.services.deudas.altas import crear_adelanto, crear_deuda_persona, crear_prestamo
from app.services.deudas.calculo import plan_prestamo
from app.services.deudas.pagos import marcar_no_pagada
from app.services.deudas.plan_salida import plan_para_salir
from app.services.deudas.te_deben import prestar
from app.services.wpp_interactivos import armar_interactivo
from app.utils.formato import formatear_monto
from tests.deudas.ayuda_debes import tasa_bcra
from tests.deudas.test_deudas_salida import _numeros
from tests.reloj import fijar_hoy
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _enviar,
    _escenario,
    _entorno_seguro,
    _ia,
    db_fixture,
)

_ = (_FIXTURES, _entorno_seguro, db_fixture)

HOY = date(2026, 12, 21)
D = Decimal
NADA = {"intent": "desconocido", "entidades": {}, "confianza": 1.0, "respuesta_usuario": "No te entendí."}
PLAN_DE_PAGOS = "Si no llegás a todo, pedí un plan de pagos antes de sacar otro préstamo."


def _plata(monto) -> str:
    return formatear_monto(D(str(monto)), Moneda.ARS, con_decimales=False)


@pytest.fixture(name="bot")
def bot_fixture(db, monkeypatch):
    """Escenario de V4a, hoy fijo, IA que no entiende nada y los mensajes completos del bot."""
    esc = _escenario(db)
    fijar_hoy(monkeypatch, HOY)
    _ia(monkeypatch, NADA)
    _numeros(monkeypatch, "1000000", total="600000", variable="225100")
    enviados: list[str] = []

    def _registrar(_numero, _payload, **kwargs):
        enviados.append(kwargs["texto"])
        return True

    monkeypatch.setattr(whatsapp_service, "_enviar_registrado", _registrar)
    esc["enviados"] = enviados
    yield esc
    for t in enviados:
        assert problemas_texto_wpp(t) == [], (t, problemas_texto_wpp(t))


def _decir(bot, texto: str) -> str:
    _enviar(TEL, texto)
    return bot["enviados"][-1]


def _galicia(db, bot, no_pagada: bool = False):
    """Préstamo de 600 mil en 12 cuotas (primera el 10/11); la 2 venció el 10/12."""
    tasa_bcra(db, "60", HOY)
    deuda = crear_prestamo(
        db, bot["usuario"], nombre="Galicia", monto=D("600000"), cuotas=12,
        billetera_id=bot["pesos"].id, fecha=date(2026, 10, 10), hoy=HOY,
    )
    if no_pagada:
        marcar_no_pagada(db, deuda, 2, hoy=HOY)
    db.commit()
    return deuda


def _persona(db, bot, nombre, monto, moneda=Moneda.ARS, fecha=date(2026, 12, 1), acordada=None):
    crear_deuda_persona(
        db, bot["usuario"], nombre=nombre, monto=D(monto), moneda=moneda, fecha=fecha,
        fecha_acordada=acordada, hoy=HOY,
    )
    db.commit()


# ---------------------------------------------------------------- lectura del texto


@pytest.mark.parametrize("texto, monto, moneda", [
    ("¿Cómo salgo de las deudas?", None, None),
    ("che, cómo hago para salir de mis deudas", None, None),
    ("¿cómo salgo de mis deudas en dólares?", None, "USD"),
    ("armame un plan para salir de las deudas", None, None),
    ("qué pago primero?", None, None),
    ("¿qué deuda me conviene pagar primero?", None, None),
    ("por cuál deuda empiezo", None, None),
    ("¿cuándo termino de pagar las deudas?", None, None),
    ("si pongo 50 mil más por mes, ¿cuándo termino?", "50000", "ARS"),
    ("y si sumo $80.000 por mes de más?", "80000", "ARS"),
    ("con 50 lucas más por mes", "50000", "ARS"),
    ("tengo 50 mil por mes para las deudas", "50000", "ARS"),
    ("si pongo 100 dólares más por mes", "100", "USD"),
])
def test_ts1_lee_el_plan(texto, monto, moneda):
    """TS1: las formas de pedir el plan, con o sin un monto por mes."""
    p = leer_salida(texto)
    assert p is not None and p.accion == "plan_salida"
    assert (p.monto, p.moneda) == (D(monto) if monto else None, moneda)


@pytest.mark.parametrize("texto, monto, moneda, meses", [
    ("me faltan 100 mil, ¿qué me conviene?", "100000", "ARS", None),
    ("me faltan 100.000 a 3 meses", "100000", "ARS", 3),
    ("necesito $ 200.000 en 6 cuotas, qué me conviene?", "200000", "ARS", 6),
    ("no llego a fin de mes, me faltan 80 lucas", "80000", "ARS", None),
    ("me faltan 100 mil hasta que cobre", "100000", "ARS", 0),
    ("necesito 2 palos a un año", "2000000", "ARS", 12),
    ("me faltan 100 mil para pagar el alquiler, qué hago", "100000", "ARS", None),
    ("¿de dónde saco 100 mil?", "100000", "ARS", None),
    ("me conviene sacar un préstamo de 500 mil?", "500000", "ARS", None),
    ("me faltan 200 dólares, qué hago", "200", "USD", None),
    ("me falta plata, ¿qué hago?", None, None, None),
    ("¿qué me conviene, un préstamo o un adelanto?", None, None, None),
])
def test_ts2_lee_lo_que_falta(texto, monto, moneda, meses):
    """TS2: cuánto falta y en cuánto tiempo se devuelve."""
    p = leer_salida(texto)
    assert p is not None and p.accion == "falta_plata"
    assert (p.monto, p.moneda, p.meses) == (D(monto) if monto else None, moneda, meses)


@pytest.mark.parametrize("texto, sobre, nombre", [
    ("¿qué pasa si no pago?", "todo", None),
    ("qué pasa si me atraso con las cuotas", "todo", None),
    ("¿qué pasa si no le pago al banco?", "todo", None),
    ("qué pasa si no pago la tarjeta", "tarjeta", None),
    ("¿qué pasa si no pago el préstamo de Galicia?", "prestamo", "galicia"),
    ("estoy atrasado con el préstamo, qué hago?", "prestamo", None),
    ("qué pasa si no le pago a mi viejo", "persona", "mi viejo"),
    ("¿qué hago si Juan no me paga?", "me_debe", "juan"),
    ("qué hago si no me devuelve la plata Juan", "me_debe", "juan"),
])
def test_ts3_lee_los_atrasos(texto, sobre, nombre):
    """TS3: a qué se refiere la pregunta de los atrasos."""
    p = leer_salida(texto)
    assert p is not None and p.accion == "que_pasa_si_no_pago"
    assert (p.sobre, p.nombre) == (sobre, nombre)


@pytest.mark.parametrize("texto", [
    "qué pasa si no pago el alquiler",
    "qué pasa si no pago la cuota del colegio",
    "me faltan 100 mil para la meta",
    "me faltan 3 cuotas de la tele",
    "me faltan 80",
    "ahora pago 5000 más por mes",
    "puedo pagar 50 mil por mes",
    "no llego a fin de mes",
    "cómo salgo de la casa",
    "conviene 300 mil contado o 3 cuotas de 120 mil",
    "gasté 5000 en el kiosco",
    "le presté 50 mil a Juan",
    "me puedo permitir un préstamo de 500 mil?",
])
def test_ts4_lo_que_no_es_de_esto_sigue_su_camino(texto):
    """TS4: si sobra algo en el mensaje, no se adivina."""
    assert leer_salida(texto) is None


# ---------------------------------------------------------------- plan para salir


def test_ts5_plan_completo_y_no_escribe(db, bot):
    """TS5: lo atrasado, el orden, cuándo termina y por cuál empezar para cerrar una antes."""
    assert _decir(bot, "cómo salgo de las deudas") == "No tenés deudas anotadas."
    assert "deudas" not in _decir(bot, "qué pago primero")
    galicia = _galicia(db, bot, no_pagada=True)
    _persona(db, bot, "Mi viejo", "80000", fecha=date(2026, 9, 1), acordada=date(2026, 11, 1))
    _persona(db, bot, "Ana", "30000")
    movimientos = len(galicia.movimientos)
    txs = db.execute(select(func.count(Transaccion.id))).scalar_one()
    plan = plan_para_salir(db, bot["usuario"], hoy=HOY)
    cuota = next(a.monto for a in plan.al_dia if a.deuda_id == galicia.id)
    saldo = next(p.saldo for p in plan.caminos[0].pasos if p.deuda_id == galicia.id)

    texto = _decir(bot, "¿Cómo salgo de las deudas?")
    assert texto == (
        "Primero ponete al día:\n"
        f"- Préstamo de Galicia: {_plata(cuota)}, venció hace 11 días\n"
        "- Tu viejo: $80.000, venció hace 50 días\n"
        "Después, poné todo lo de más en la primera y, al terminarla, en la que sigue:\n"
        f"1. Préstamo de Galicia: {_plata(saldo)}\n"
        "2. Ana: $30.000\n"
        "Con $87.000 más por mes terminás en abril de 2027.\n"
        "Así pagás menos intereses. Para cerrar una antes, empezá por lo de Ana.\n"
        "Usé la mitad de lo que te suele quedar. Otro monto: _si pongo 50000 más por mes_."
    )
    # La lista numerada no se convierte en botones: no hay nada para elegir
    assert armar_interactivo(texto) is None
    assert _decir(bot, "¿qué deuda pago primero?") == texto
    db.expire_all()
    assert len(galicia.movimientos) == movimientos
    assert db.execute(select(func.count(Transaccion.id))).scalar_one() == txs
    assert not db.execute(
        select(ConversacionWpp).where(ConversacionWpp.slot_filling_activo.is_(True))
    ).scalars().all()


def test_ts6_una_sola_deuda_y_el_ahorro(db, bot):
    """TS6: con una sola, a esa; meses antes y ahorro del mismo plan que la web."""
    _galicia(db, bot)
    ahorro = plan_para_salir(db, bot["usuario"], hoy=HOY).caminos[0].ahorro
    assert _decir(bot, "cómo salgo de las deudas") == (
        "Poné lo que puedas de más en el préstamo de Galicia.\n"
        "Con $87.000 más por mes terminás en abril de 2027, 6 meses antes.\n"
        f"Te ahorrás unos {_plata(ahorro)} de intereses (estimado).\n"
        "Usé la mitad de lo que te suele quedar. Otro monto: _si pongo 50000 más por mes_."
    )
    otro = plan_para_salir(db, bot["usuario"], "ARS", D("50000"), HOY).caminos[0]
    assert _decir(bot, "si pongo 50 mil más por mes, cuándo termino?") == (
        f"Con $50.000 más por mes terminás en mayo de 2027, {otro.meses_antes} meses antes.\n"
        f"Te ahorrás unos {_plata(otro.ahorro)} de intereses (estimado)."
    )


def test_ts7_con_un_monto_contesta_corto(db, bot):
    """TS7: "si pongo X" dice cuándo termina y a cuál ponerlo; en otra moneda, solo si hay."""
    _galicia(db, bot, no_pagada=True)
    _persona(db, bot, "Ana", "30000")
    assert _decir(bot, "si pongo 50 mil más por mes") == (
        "Con $50.000 más por mes terminás en mayo de 2027.\n"
        "Poné todo lo de más en el préstamo de Galicia y, al terminar, en la que sigue.\n"
        "Eso, después de ponerte al día con lo atrasado."
    )
    assert _decir(bot, "si pongo 50 dólares más por mes") == "No tenés deudas anotadas en dólares."
    _persona(db, bot, "Leo", "100", moneda=Moneda.USD)
    assert _decir(bot, "si pongo 20 dólares más por mes") == (
        "Con US$20 más por mes terminás en abril de 2027."
    )
    assert _decir(bot, "cómo salgo de las deudas").endswith(
        "\nLas que están en dólares: _cómo salgo de mis deudas en dólares_."
    )


def test_ts8_sin_saber_cuanto_queda(db, bot, monkeypatch):
    """TS8: sin ingreso habitual dice cómo viene y con qué frase probar un monto."""
    _numeros(monkeypatch, None)
    _persona(db, bot, "Mi viejo", "80000")
    probar = "\nMirá cuánto cambia si sumás algo: _si pongo 50000 más por mes_."
    assert _decir(bot, "cómo salgo de las deudas") == (
        "Poné lo que puedas de más en lo de tu viejo.\n"
        "Como venís, lo de tu viejo no baja solo." + probar
    )
    _persona(db, bot, "Ana", "30000")
    assert "\nComo venís, hay 2 deudas que no bajan solas.\n" in _decir(bot, "cómo salgo de las deudas")
    assert _decir(bot, "si pongo 10 mil más por mes").startswith(
        "Con $10.000 más por mes terminás en octubre de 2027."
    )


def test_ts9_solo_un_adelanto_o_solo_lo_vencido(db, bot):
    """TS9: el adelanto se paga solo; lo que se cierra al ponerse al día no se repite."""
    tasa_bcra(db, "60", HOY)
    crear_adelanto(db, bot["usuario"], nombre="Sueldo", monto=D("100000"),
                   billetera_id=bot["pesos"].id, hoy=HOY)
    db.commit()
    assert _decir(bot, "cómo salgo de las deudas") == "Como venís, terminás en enero de 2027."
    _persona(db, bot, "Juan", "50000", fecha=date(2026, 9, 1), acordada=date(2026, 12, 20))
    assert _decir(bot, "cómo salgo de las deudas") == (
        "Primero ponete al día:\n- Juan: $50.000, venció hace 1 día"
    )


# ---------------------------------------------------------------- me falta plata


def test_ts10_opciones_hasta_cobrar(db, bot):
    """TS10: una línea por opción, de la que menos cuesta a la que más; sin dato, lo dice."""
    sin_dato = _decir(bot, "me faltan 100 mil, ¿qué me conviene?")
    assert "- Préstamo: todavía no hay datos para estimar cuánto cuesta\n" in sin_dato
    assert "estimados" not in sin_dato
    tasa_bcra(db, "60", HOY)
    db.commit()
    texto = _decir(bot, "me faltan 100 mil, ¿qué me conviene?")
    assert texto == (
        "$100.000 hasta que cobres, de la que menos cuesta a la que más:\n"
        "- Usar lo que tenés guardado: sin interés\n"
        "- Pedirle a alguien de confianza: sin interés\n"
        "- Adelanto de sueldo: unos $2.188 de interés\n"
        "- Quedar en negativo, si tu banco te deja: unos $2.188 de interés\n"
        "- Préstamo: unos $6.050 de interés\n"
        "Son números estimados: antes de aceptar, compará con lo que te ofrecen.\n"
        "Para más tiempo, decime _me faltan 100000 a 6 meses_."
    )
    assert armar_interactivo(texto) is None


def test_ts11_en_meses_y_lo_que_no_alcanza(db, bot, monkeypatch):
    """TS11: usa el primer plazo que alcanza y lo dice; aviso del 35%; lo que no alcanza, al final."""
    assert [plazo_cercano(m) for m in (None, 0, 1, 2, 3, 4, 7, 12, 24)] == [0, 0, 0, 3, 3, 6, 12, 12, 12]
    tasa_bcra(db, "60", HOY)
    db.commit()
    _numeros(monkeypatch, "300000")
    plan = plan_prestamo(900000, 6, 60)
    pct = round(plan[0].total * 100 / 300000)
    assert _decir(bot, "me faltan 900 mil a 4 meses") == (
        "$900.000 a 6 meses, de la que menos cuesta a la que más:\n"
        "- Pedirle a alguien de confianza: sin interés\n"
        f"- Préstamo: 6 cuotas de unos {_plata(plan[0].total)}, "
        f"unos {_plata(sum(c.costo for c in plan))} de interés\n"
        "- Usar lo que tenés guardado: no alcanza, pero te faltaría menos\n"
        f"Las cuotas serían el {pct}% de lo que te entra.\n"
        "Lo recomendable es no pasar del 35%.\n"
        "Son números estimados: antes de aceptar, compará con lo que te ofrecen.\n"
        "Comparo hasta que cobres, o a 3, 6 o 12 meses."
    )
    assert _decir(bot, "me faltan 900 mil a 6 meses").endswith("con lo que te ofrecen.")
    assert "- Adelanto de sueldo: no alcanza, suelen dar hasta la mitad del sueldo\n" in _decir(
        bot, "me faltan 900 mil"
    )


def test_ts12_falta_el_monto_o_es_en_dolares(bot):
    """TS12: sin monto pide el dato con un ejemplo que el bot entiende."""
    ejemplo = "me faltan 100000, qué me conviene"
    assert leer_salida(ejemplo).monto == D("100000")
    assert _decir(bot, "me falta plata, ¿qué hago?") == f"Decime cuánto te falta, así: _{ejemplo}_."
    assert _decir(bot, "me faltan 200 dólares, qué hago") == (
        f"Eso lo comparo en pesos. Decime cuánto te falta, así: _{ejemplo}_."
    )


# ---------------------------------------------------------------- ¿qué pasa si no pago?


def test_ts13_sin_nada_atrasado(db, bot, monkeypatch):
    """TS13: explica cómo funciona; "nada atrasado" también mira tarjetas y facturas."""
    general = f"{TEXTO_QUE_PASA}\n{PLAN_DE_PAGOS}"
    assert _decir(bot, "¿qué pasa si no pago?") == f"Hoy no tenés nada atrasado.\n{general}"
    assert _decir(bot, "qué pasa si no pago la tarjeta") == general
    assert _decir(bot, "¿qué pasa si no pago el préstamo de Santander?") == general
    monkeypatch.setattr(
        deudas_salida_wpp.recordatorios_service, "vencimientos",
        lambda *a, **k: [{"atrasado": True, "sentido": "pagar"}],
    )
    assert _decir(bot, "¿qué pasa si no pago?") == general


def test_ts14_explica_lo_mas_urgente(db, bot):
    """TS14: bancos antes que personas; el resto, en una línea."""
    _galicia(db, bot, no_pagada=True)
    _persona(db, bot, "Mi viejo", "80000", fecha=date(2026, 9, 1), acordada=date(2026, 11, 1))
    galicia = (
        "Préstamo de Galicia: 11 días de atraso.\n"
        "Para los bancos seguís al día.\nSi pagás hasta el 10/01, eso no cambia.\n" + PLAN_DE_PAGOS
    )
    assert _decir(bot, "¿qué pasa si no pago?") == (
        f"{galicia}\nTambién tenés con atraso: lo de tu viejo."
    )
    assert _decir(bot, "¿qué pasa si no pago el préstamo de Galicia?") == galicia
    assert _decir(bot, "¿qué pasa si no le pago a Galicia?") == galicia


def test_ts15_con_personas_de_los_dos_lados(db, bot):
    """TS15: con personas, acordar otra fecha; si no hay nada anotado, sigue su camino."""
    otra = "Si necesitás más tiempo, acordá otra fecha y cambiala en miargentum.com"
    tiempo = "Si le das más tiempo, cambiá la fecha en miargentum.com y te aviso antes."
    assert _decir(bot, "qué pasa si no le pago a Juan").startswith("No te entendí.")
    _persona(db, bot, "Mi viejo", "80000", fecha=date(2026, 9, 1), acordada=date(2026, 11, 1))
    _persona(db, bot, "Ana", "30000", acordada=date(2027, 1, 15))
    for nombre, acordada in (("Juan", date(2026, 12, 1)), ("Leo", None)):
        prestar(db, bot["usuario"], nombre=nombre, monto=D("20000"), fecha=date(2026, 11, 1),
                fecha_acordada=acordada, hoy=HOY)
    db.commit()
    assert _decir(bot, "qué pasa si no le pago a mi viejo") == (
        f"Tu viejo: 50 días de atraso.\nQuedaste en devolver el 1/11.\n{otra}"
    )
    assert _decir(bot, "qué pasa si no le pago a Ana") == f"Le debés $30.000 a Ana, para el 15/01.\n{otra}"
    assert _decir(bot, "qué hago si Juan no me paga") == (
        f"Juan: 20 días de atraso.\nQuedó en devolverte el 1/12.\n{tiempo}"
    )
    assert _decir(bot, "qué hago si no me paga Leo") == f"Leo te debe $20.000.\n{tiempo}"


# ---------------------------------------------------------------- valor de hoy


def test_ts16_cuanto_vale_hoy(db, bot):
    """TS16: la línea de la inflación sale en las consultas por persona, solo si cambió bastante."""
    for mes, indice in (("2026-06", 100), ("2026-11", 120)):
        db.add(IPCCache(fecha_dato=mes, indice_acumulado=indice))
    prestar(db, bot["usuario"], nombre="Juan", monto=D("50000"), fecha=date(2026, 6, 10), hoy=HOY)
    db.commit()
    texto = _decir(bot, "¿cuánto me debe Juan?")
    assert texto.startswith("Juan te debe $50.000.\nPor la inflación, equivale a unos $")
    assert texto.endswith(" de hoy.")
    for frase in ("¿cuánto vale hoy lo que me debe Juan?", "cuánto vale lo que me debe Juan en plata de hoy"):
        assert leer_pedido(frase, HOY).persona == "Juan"
        assert _decir(bot, frase) == texto
    _persona(db, bot, "Ana", "30000", fecha=date(2026, 12, 10))
    assert _decir(bot, "¿cuánto le debo a Ana?") == "Le debés $30.000 a Ana."
    assert leer_pedido("cuánto vale hoy lo que le debo a Ana", HOY).accion == "consulta_persona_debes"
