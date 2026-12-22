# -*- coding: utf-8 -*-
"""
7.1 T6: deudas por WhatsApp con paridad con la web (sin IA: el bot lee el pedido solo).

Escenario de V4a: Galicia (Pesos y Dólares), Mercado Pago (Disponible) y Santander en pesos
(tres cuentas de día a día en pesos y una en dólares). Cada pedido propone con una sola
pregunta (o pregunta la cuenta) y anota con los mismos servicios que la web. Devolver o
cobrar sin nada anotado anota lo que faltaba y queda saldado (P1). Los textos cumplen
REGLAS_TEXTOS_WHATSAPP (D24).
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import Billetera
from app.models.deuda import Deuda, EstadoDeuda, SentidoDeuda, TipoDeuda
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.routers.whatsapp import deudas_wpp
from app.routers.whatsapp.deudas_texto_wpp import leer_pedido, quien_wpp
from app.services.deudas.te_deben import prestar
from tests.reloj import fijar_hoy
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _enviar,
    _escenario,
    _ia,
    _usuario,
    _entorno_seguro,
    db_fixture,
)
from tests.wpp_familias_helpers import instalar_enviados

_ = (_FIXTURES, _entorno_seguro, db_fixture)

HOY = date(2026, 12, 21)
NADA = {
    "intent": "desconocido",
    "entidades": {},
    "confianza": 1.0,
    "respuesta_usuario": "No te entendí.",
}


@pytest.fixture(name="bot")
def bot_fixture(db, monkeypatch):
    """Escenario de V4a, hoy fijo, IA que no entiende nada y los mensajes del bot."""
    esc = _escenario(db)
    fijar_hoy(monkeypatch, HOY)
    _ia(monkeypatch, NADA)
    enviados = instalar_enviados(monkeypatch)
    esc["enviados"] = enviados
    return esc


def _deudas(db, sentido=None) -> list[Deuda]:
    db.expire_all()
    q = select(Deuda)
    if sentido is not None:
        q = q.where(Deuda.sentido == sentido)
    return list(db.execute(q).scalars().all())


def _saldo(db, b: Billetera) -> Decimal:
    db.expire_all()
    return db.get(Billetera, b.id).saldo_actual


def _textos_ok(enviados: list[str]) -> None:
    for t in enviados:
        assert problemas_texto_wpp(t) == [], (t, problemas_texto_wpp(t))


# ---------------------------------------------------------------- lectura del texto


@pytest.mark.parametrize(
    "texto, accion, monto, persona, moneda",
    [
        ("me prestó 200 mil mi viejo", "debes_persona", "200000", "mi viejo", None),
        ("Mi viejo me prestó 200 mil", "debes_persona", "200000", "Mi viejo", None),
        ("le presté 50 lucas a Juan", "te_deben", "50000", "Juan", None),
        ("A Juan le presté 50 mil ayer", "te_deben", "50000", "Juan", None),
        ("presté 3000 a Ana", "te_deben", "3000", "Ana", None),
        ("Juan me devolvió 20 mil de lo que le presté", "cobrar", "20000", "Juan", None),
        ("me devolvió 5000 Ángela", "cobrar", "5000", "Ángela", None),
        ("le devolví 20 mil a Juan de lo que me prestó", "devolver", "20000", "Juan", None),
        ("le pagué a Juan 30 mil de lo que le debía", "devolver", "30000", "Juan", None),
        ("me prestó 200 dólares mi hermana", "debes_persona", "200", "mi hermana", "USD"),
        ("saqué un préstamo de 500 mil en 12 cuotas", "prestamo", "500000", None, None),
        ("me dieron un crédito personal de 1 palo en 24 cuotas", "prestamo", "1000000", None, None),
        ("pedí un adelanto de sueldo de 300 mil", "adelanto", "300000", None, None),
    ],
)
def test_tw1_lee_los_pedidos(texto, accion, monto, persona, moneda):
    """TW1: entiende altas y devoluciones en criollo (lucas, mil, palo, dólares)."""
    p = leer_pedido(texto, HOY)
    assert p is not None and p.accion == accion
    assert p.monto == Decimal(monto)
    assert p.persona == persona
    assert p.moneda == moneda


@pytest.mark.parametrize(
    "texto",
    [
        "me devolvieron 25000 de kuma",
        "gasté 5000 en el kiosco",
        "le pasé 5000 a Juan",
        "mi viejo me prestó el auto",
        "me puedo permitir pedir un préstamo de 500 mil?",
        "le presté plata a juan?",
        "empecé a pagar 15000 del Gimnasio del barrio por mes",
        "me prestaron 30 mil para la reforma de la casa del fondo de mi abuela",
        "cuánta plata tengo",
    ],
)
def test_tw2_lo_que_no_es_de_deudas_sigue_su_camino(texto):
    """TW2: gastos, reintegros, pases y preguntas de otras cosas no son de deudas."""
    assert leer_pedido(texto, HOY) is None


def test_tw3_consultas_y_nombres():
    """TW3: las preguntas y cómo nombra el bot a la persona ("mi viejo" -> "tu viejo")."""
    assert leer_pedido("¿cuánto debo?", HOY).accion == "consulta_debes"
    assert leer_pedido("quién me debe?", HOY).accion == "consulta_te_deben"
    p = leer_pedido("¿Cuánto me debe Juan?", HOY)
    assert (p.accion, p.persona) == ("consulta_persona_te_debe", "Juan")
    p = leer_pedido("cuanto le debo a mi viejo", HOY)
    assert (p.accion, p.persona) == ("consulta_persona_debes", "mi viejo")
    assert leer_pedido("¿qué vence?", HOY).accion == "consulta_vence"
    assert quien_wpp("Mi viejo") == "tu viejo"
    assert quien_wpp("Mis viejos", al_inicio=True) == "Tus viejos"
    assert quien_wpp("Juan") == "Juan"


# ---------------------------------------------------------------- altas


def test_tw4_te_presto_pregunta_la_cuenta_y_anota(db, bot):
    """TW4: con varias cuentas en pesos pregunta a cuál entró; el número anota sin otra pregunta."""
    env = bot["enviados"]
    _enviar(TEL, "me prestó 200 mil mi viejo")
    assert env[-1].startswith("¿A qué cuenta entró?\n1. ")
    assert not _deudas(db)
    opciones = env[-1].split("\n")[1:]
    n = next(i for i, linea in enumerate(opciones, 1) if "Disponible" in linea)
    antes = _saldo(db, bot["disponible"])
    _enviar(TEL, str(n))
    assert env[-1] == "Listo, anoté que tu viejo te prestó $200.000."
    d = _deudas(db)[0]
    assert (d.sentido, d.tipo, d.nombre) == (SentidoDeuda.DEBES, TipoDeuda.PERSONA, "Mi viejo")
    assert _saldo(db, bot["disponible"]) == antes + Decimal("200000")
    _textos_ok(env)


def test_tw5_le_preste_con_cuenta_propone_y_suma(db, bot):
    """TW5: la cuenta escrita va directo a la pregunta Sí/No; un segundo préstamo suma."""
    env = bot["enviados"]
    antes = _saldo(db, bot["santander"])
    _enviar(TEL, "le presté 50 lucas a Juan desde Santander")
    assert env[-1] == "¿Anoto que le prestaste $50.000 a Juan desde Santander?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que le prestaste $50.000 a Juan."
    _enviar(TEL, "le presté 10 mil a juan desde santander")
    _enviar(TEL, "dale")
    assert env[-1] == (
        "Listo, anoté que le prestaste $10.000 a Juan.\nTe debe $60.000 en total.\n"
        "Santander quedó en negativo."
    )
    assert len(_deudas(db, SentidoDeuda.TE_DEBEN)) == 1
    assert _saldo(db, bot["santander"]) == antes - Decimal("60000")
    _textos_ok(env)


def test_tw6_cobrar_hasta_saldar(db, bot):
    """TW6: lo que te devuelven entra a la cuenta y baja lo que te deben hasta saldarlo."""
    env = bot["enviados"]
    _enviar(TEL, "le presté 60 mil a Juan desde Santander")
    _enviar(TEL, "sí")
    antes = _saldo(db, bot["santander"])
    _enviar(TEL, "Juan me devolvió 20 mil en Santander")
    assert env[-1] == "¿Anoto que Juan te devolvió $20.000 en Santander?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que Juan te devolvió $20.000.\nTe debe $40.000."
    _enviar(TEL, "juan me devolvió 40 mil en santander")
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que Juan te devolvió $40.000.\nYa no te debe nada."
    assert _deudas(db, SentidoDeuda.TE_DEBEN)[0].estado == EstadoDeuda.SALDADA
    assert _saldo(db, bot["santander"]) == antes + Decimal("60000")
    _textos_ok(env)


def test_tw7_cobrar_sin_nada_anotado_queda_saldado(db, bot):
    """TW7 (P1): si no había nada anotado, lo avisa, lo anota y queda saldado."""
    env = bot["enviados"]
    antes = _saldo(db, bot["santander"])
    _enviar(TEL, "Ana me devolvió 5000 en Santander")
    assert env[-1] == (
        "No tenías nada anotado con Ana: queda saldado.\n"
        "¿Anoto que Ana te devolvió $5.000 en Santander?"
    )
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que Ana te devolvió $5.000.\nYa no te debe nada."
    d = _deudas(db, SentidoDeuda.TE_DEBEN)[0]
    assert (d.nombre, d.estado) == ("Ana", EstadoDeuda.SALDADA)
    assert _saldo(db, bot["santander"]) == antes + Decimal("5000")
    _textos_ok(env)


def test_tw8_en_dolares_con_una_sola_cuenta_y_devolver(db, bot):
    """TW8: en dólares la única cuenta en dólares se usa sin preguntar; devolver baja la deuda."""
    env = bot["enviados"]
    _enviar(TEL, "me prestó 100 dólares mi hermana")
    assert env[-1] == "¿Anoto que tu hermana te prestó US$100 en Galicia · Dólares?"
    _enviar(TEL, "sí")
    _enviar(TEL, "le devolví 40 dólares a mi hermana")
    assert env[-1] == "¿Anoto que le devolviste US$40 a tu hermana desde Galicia · Dólares?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que le devolviste US$40 a tu hermana.\nLe debés US$60."
    d = _deudas(db, SentidoDeuda.DEBES)[0]
    assert d.moneda == Moneda.USD
    _textos_ok(env)


def test_tw9_prestamo_con_cuota_real(db, bot):
    """TW9: préstamo con la cuota que dijo: la primera sale sola de la cuenta al mes."""
    env = bot["enviados"]
    _enviar(TEL, "saqué un préstamo de 600 mil en Galicia en 12 cuotas de 65 mil")
    assert env[-1] == "¿Anoto un préstamo de $600.000 en 12 cuotas de $65.000 en Galicia · Pesos?"
    _enviar(TEL, "sí")
    primera = HOY + timedelta(days=31)
    assert env[-1] == (
        "Listo, anoté tu préstamo de Galicia: 12 cuotas de $65.000.\n"
        f"La primera sale sola de Galicia · Pesos el {primera.day}/{primera.month:02d}."
    )
    d = _deudas(db)[0]
    assert (d.tipo, d.cantidad_cuotas, d.cuota_informada) == (
        TipoDeuda.PRESTAMO, 12, Decimal("65000.00")
    )
    _textos_ok(env)


def test_tw10_prestamo_sin_cuotas_pide_el_dato(db, bot):
    """TW10: sin cuotas no adivina: pide el dato con un ejemplo y no anota nada."""
    env = bot["enviados"]
    _enviar(TEL, "saqué un préstamo de 500 mil")
    assert env[-1] == (
        "Decime también en cuántas cuotas, así: _saqué un préstamo de 500000 en 12 cuotas_."
    )
    assert not _deudas(db)
    _textos_ok(env)


def test_tw11_adelanto_de_sueldo(db, bot):
    """TW11: el adelanto entra a la cuenta y se descuenta solo el próximo cobro."""
    env = bot["enviados"]
    _enviar(TEL, "pedí un adelanto de sueldo de 300 mil en Santander")
    assert env[-1] == "¿Anoto un adelanto de sueldo de $300.000 en Santander?"
    _enviar(TEL, "sí")
    lineas = env[-1].split("\n")
    assert lineas[0] == "Listo, anoté tu adelanto de sueldo de $300.000."
    assert lineas[1].startswith("Se descuenta solo de Santander el ")
    d = _deudas(db)[0]
    assert (d.tipo, d.nombre) == (TipoDeuda.ADELANTO_SUELDO, "Santander")
    _textos_ok(env)


def test_tw12_no_cancela_y_otra_cosa_cierra_la_pregunta(db, bot):
    """TW12: "no" no anota nada; otro mensaje cierra la pregunta y sigue su camino."""
    env = bot["enviados"]
    _enviar(TEL, "le presté 50 mil a Juan desde Santander")
    _enviar(TEL, "no")
    assert env[-1] == "Listo, no lo anoto."
    assert deudas_wpp.buscar_deuda_pendiente(db, bot["usuario"].id) is None
    _enviar(TEL, "le presté 50 mil a Juan desde Santander")
    _enviar(TEL, "gasté 3000 en el kiosco")
    _enviar(TEL, "sí")
    assert not _deudas(db)
    assert deudas_wpp.buscar_deuda_pendiente(db, bot["usuario"].id) is None


def test_tw13_borrar_eso_no_toca_la_deuda(db, bot):
    """TW13: "borrá eso" o "eran 30000" después de anotar una deuda avisan que va en la web."""
    env = bot["enviados"]
    _enviar(TEL, "le presté 50 mil a Juan desde Santander")
    _enviar(TEL, "sí")
    n_tx = len(db.execute(select(Transaccion)).scalars().all())
    _enviar(TEL, "eran 30000")
    assert env[-1] == "Las deudas no se cambian por acá. Hacelo en miargentum.com"
    _enviar(TEL, "le presté 10 mil a Ana desde Santander")
    _enviar(TEL, "sí")
    n_tx = len(db.execute(select(Transaccion)).scalars().all())
    _enviar(TEL, "borrá eso")
    assert env[-1] == "Las deudas no se borran por acá. Hacelo en miargentum.com"
    assert len(db.execute(select(Transaccion)).scalars().all()) == n_tx
    assert len(_deudas(db)) == 2


# ---------------------------------------------------------------- consultas


def test_tw14_consultas_con_deudas(db, bot):
    """TW14: cuánto debés, quién te debe, por persona y qué vence (con lo pactado)."""
    env = bot["enviados"]
    u = bot["usuario"]
    _enviar(TEL, "me prestó 200 mil mi viejo en Santander")
    _enviar(TEL, "sí")
    _enviar(TEL, "me prestó 100 dólares mi hermana")
    _enviar(TEL, "sí")
    prestar(db, u, nombre="Juan", monto=Decimal("50000"), fecha_acordada=HOY + timedelta(days=3),
            hoy=HOY)
    db.commit()
    _enviar(TEL, "¿cuánto debo?")
    assert env[-1] == (
        "Debés $200.000 y US$100:\n- Tu viejo: $200.000\n- Tu hermana: US$100"
    )
    _enviar(TEL, "¿quién me debe?")
    assert env[-1] == "Te deben $50.000:\n- Juan: $50.000, quedó para el 24/12"
    _enviar(TEL, "¿cuánto me debe Juan?")
    assert env[-1] == "Juan te debe $50.000."
    _enviar(TEL, "cuanto le debo a mi viejo")
    assert env[-1] == "Le debés $200.000 a tu viejo."
    _enviar(TEL, "cuanto le debo a Pedro")
    assert env[-1] == "No le debés nada a Pedro."
    _enviar(TEL, "¿qué vence?")
    assert env[-1] == "En los próximos 7 días:\n- Juan te devuelve $50.000 el 24/12"
    _textos_ok(env)


def test_tw15_consultas_sin_nada(db, bot):
    """TW15: sin deudas, cada pregunta tiene su respuesta corta."""
    env = bot["enviados"]
    _enviar(TEL, "cuánto debo")
    assert env[-1] == "No tenés deudas anotadas."
    _enviar(TEL, "quienes me deben")
    assert env[-1] == "No tenés anotado que alguien te deba plata."
    _enviar(TEL, "qué vence?")
    assert env[-1] == "No te vence nada en los próximos 7 días."
    _textos_ok(env)


def test_tw16_sin_cuentas_en_esa_moneda(db, monkeypatch):
    """TW16: sin cuentas en dólares, lo de personas va sin cuenta y el préstamo pide crearla."""
    _usuario(db, "sin")
    fijar_hoy(monkeypatch, HOY)
    _ia(monkeypatch, NADA)
    env = instalar_enviados(monkeypatch)
    _enviar(TEL, "le presté 50 dólares a Juan")
    assert env[-1] == (
        "No tenés cuentas en dólares: va sin cuenta.\n¿Anoto que le prestaste US$50 a Juan?"
    )
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que le prestaste US$50 a Juan."
    _enviar(TEL, "saqué un préstamo de 500 dólares en 6 cuotas")
    assert env[-1] == "No tenés cuentas en dólares. Creala en miargentum.com"
    assert len(_deudas(db)) == 1
    _textos_ok(env)
