# -*- coding: utf-8 -*-
"""
7.1 T6b: lo demás de deudas por WhatsApp, sin IA y con los mismos servicios que la web.

Responder a un recordatorio o saldar sin decir el monto, perdonar, préstamo (cuota atrasada,
cuota que no se pagó, cuota real y cancelar), dividir un gasto, "¿Qué era?" con lo que te
debían, la pregunta del descubierto y el peso de las cuotas en ¿me lo puedo permitir?.
Escenario de V4a (Galicia Pesos y Dólares, Mercado Pago Disponible y Santander). Los mensajes se
leen completos, como salen del buzón (con el aviso o la pregunta del final).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import Billetera
from app.models.deuda import Deuda, EstadoDeuda, SentidoDeuda, TipoDeuda
from app.models.notificacion import NivelNotificacion, Notificacion, TipoNotificacion
from app.models.subcategoria import Subcategoria
from app.models.transaccion import TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.routers.whatsapp.deudas_preguntas_wpp import agregar_preguntas_deudas
from app.routers.whatsapp.deudas_texto_acciones_wpp import leer_accion, leer_me_debia
from app.routers.whatsapp.interactivos_entrada import traducir_id_a_texto
from app.services import whatsapp_service
from app.services.deudas import errores, resumen_deudas
from app.services.deudas.altas import crear_deuda_persona, crear_prestamo
from app.services.deudas.te_deben import prestar
from app.services.permitirse_textos import armar_respuesta_permitirse
from app.services.recordatorios_service import recordatorios_de_deudas
from app.services.wpp_interactivos import armar_interactivo
from tests.reloj import fijar_hoy
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _enviar,
    _escenario,
    _entorno_seguro,
    _ia,
    _resp_grabacion,
    db_fixture,
)

_ = (_FIXTURES, _entorno_seguro, db_fixture)

HOY = date(2026, 12, 21)
D = Decimal
NADA = {"intent": "desconocido", "entidades": {}, "confianza": 1.0, "respuesta_usuario": "No te entendí."}


@pytest.fixture(name="bot")
def bot_fixture(db, monkeypatch):
    """Escenario de V4a, hoy fijo, IA que no entiende nada y los mensajes completos del bot."""
    esc = _escenario(db)
    fijar_hoy(monkeypatch, HOY)
    _ia(monkeypatch, NADA)
    enviados: list[str] = []
    payloads: list[dict] = []

    def _registrar(_numero, payload, **kwargs):
        enviados.append(kwargs["texto"])
        payloads.append(payload)
        return True

    monkeypatch.setattr(whatsapp_service, "_enviar_registrado", _registrar)
    esc["enviados"], esc["payloads"] = enviados, payloads
    yield esc
    for t in enviados:
        assert problemas_texto_wpp(t) == [], (t, problemas_texto_wpp(t))


def _deudas(db, sentido=None) -> list[Deuda]:
    db.expire_all()
    q = select(Deuda)
    if sentido is not None:
        q = q.where(Deuda.sentido == sentido)
    return list(db.execute(q).scalars().all())


def _saldo(db, b: Billetera) -> Decimal:
    db.expire_all()
    return db.get(Billetera, b.id).saldo_actual


def _gasto_ia(monkeypatch, monto, descripcion="Cena", billetera="Galicia", categoria="Restaurantes"):
    _ia(monkeypatch, _resp_grabacion(float(monto), categoria, descripcion, billetera=billetera))


def _ingreso_ia(monkeypatch, monto, billetera="Galicia"):
    r = _resp_grabacion(float(monto), "Cobros de personas", "Transferencia", billetera=billetera)
    r["entidades"].update(tipo="ingreso", billetera_destino=billetera, billetera_origen=None)
    _ia(monkeypatch, r)


def _tx(db, tipo=TipoTransaccion.EGRESO) -> list[Transaccion]:
    db.expire_all()
    return list(db.execute(
        select(Transaccion).where(Transaccion.tipo == tipo, Transaccion.movimiento_deuda_id.is_(None))
    ).scalars().all())


def _recordar(db, u) -> None:
    """Lo que deja el job de las 07:00: un aviso por cada deuda que vence hoy o en dos días."""
    for r in recordatorios_de_deudas(db, u.id, HOY, 2):
        db.add(Notificacion(
            id=uuid4(), usuario_id=u.id, tipo=TipoNotificacion.CUOTA_VENCE,
            nivel=NivelNotificacion.FINANCIERA_IMPORTANTE, mensaje="Vence.", canal_web=True,
            canal_whatsapp=True, enviada_whatsapp=False, archivada=False, datos_template=r.datos(),
        ))
    db.commit()


# ---------------------------------------------------------------- lectura del texto


@pytest.mark.parametrize(
    "texto, accion, persona",
    [
        ("ya me devolvió", "ya_cobre", None),
        ("Juan ya me pagó todo", "ya_cobre", "Juan"),
        ("me pagó Juan lo que me debía", "ya_cobre", "Juan"),
        ("ya le devolví todo a mi viejo", "ya_devolvi", "mi viejo"),
        ("saldé la deuda con Juan", "ya_devolvi", "Juan"),
        ("sí, ya lo pagué", "ya_pague", None),
        ("ya está paga", "ya_pague", None),
        ("listo, ya la pagué ayer", "ya_pague", None),
        ("le perdono la deuda a Ángela", "perdonar", "Ángela"),
        ("le perdoné los 30 mil a Juan", "perdonar", "Juan"),
        ("mi viejo me perdonó la deuda", "me_perdonaron", "mi viejo"),
        ("la cuota del préstamo es de 68 mil", "cuota_real", None),
        ("me debitaron 68 mil de la cuota del préstamo", "cuota_real", None),
        ("pagué la cuota 3 del préstamo de Galicia", "pague_cuota", None),
        ("no pude pagar la cuota del préstamo", "no_pague_cuota", None),
        ("cancelé el préstamo de Galicia con 400 mil", "cancelar_prestamo", None),
        ("dividilo con Juan y Ana", "dividir", None),
        ("la mitad es de Juan", "dividir", None),
        ("dividilo con mis amigos", "dividir_sin_nombres", None),
        ("la mitad es de Juan y Ana", "dividir_sin_nombres", None),
        ("Juan me debe 20 mil de la cena", "me_debe", "Juan"),
        ("le debo 50 lucas a mi viejo", "le_debo", "mi viejo"),
    ],
)
def test_tx1_lee_las_acciones(texto, accion, persona):
    """TX1: entiende recordatorios, perdón, préstamo y dividir en criollo."""
    p = leer_accion(texto, HOY)
    assert p is not None and (p.accion, p.persona) == (accion, persona)


@pytest.mark.parametrize(
    "texto",
    [
        "me pagaron", "me devolvieron 3000 de coto", "ya pagué la luz", "cancelé netflix",
        "le pagué 5000 a Juan", "gasté 60 mil en la cena con Juan y Ana", "perdoná, me equivoqué",
        "saqué un préstamo", "pagué el resumen de la visa", "¿ya me devolvió Juan?",
        "gasté 5000 en el kiosco", "cobré el sueldo", "debo 20 mil de la luz",
        "le debo 20 mil al banco",
    ],
)
def test_tx2_lo_demas_sigue_su_camino(texto):
    """TX2: gastos, reintegros, bajas y preguntas no son de estas acciones."""
    assert leer_accion(texto, HOY) is None


def test_tx3_lee_los_datos():
    """TX3: número de cuota, cuenta, montos por persona y el gasto que viene en el mensaje."""
    p = leer_accion("pagué 68.500,50 de la cuota 3 del préstamo de Banco Nación desde Santander", HOY)
    assert (p.numero, p.monto, p.lugar, p.cuenta) == (3, D("68500.50"), "Banco Nación", "Santander")
    p = leer_accion("dividilo con Juan 20 mil, Ana 10 mil y yo", HOY)
    assert [(x.nombre, x.monto) for x in p.personas] == [("Juan", D("20000")), ("Ana", D("10000"))]
    p = leer_accion("gasté 60 mil en la cena, dividilo entre Juan y mi hermana", HOY)
    assert p.cabeza == "gasté 60 mil en la cena"
    assert [x.nombre for x in p.personas] == ["Juan", "mi hermana"]
    p = leer_accion("la cuota 68 lucas es la real del préstamo", HOY)
    assert (p.numero, p.monto) == (None, D("68000"))
    assert leer_accion("dividí la cena con Juan", HOY).gasto == "cena"
    assert leer_accion("ya le devolví a Juan ayer", HOY).fecha == HOY - timedelta(days=1)
    assert leer_me_debia("era lo que me debía Juan") == ("Juan",)
    assert leer_me_debia("me debían") == (None,)
    assert leer_me_debia("era un regalo") is None


# ---------------------------------------------------------------- recordatorios y saldar


def test_tx4_responder_a_un_recordatorio(db, bot, monkeypatch):
    """TX4: "ya me devolvió" después del recordatorio propone lo de Juan, no lo de Ana."""
    env, u = bot["enviados"], bot["usuario"]
    prestar(db, u, nombre="Juan", monto=D("50000"), fecha_acordada=HOY, hoy=HOY)
    prestar(db, u, nombre="Ana", monto=D("8000"), fecha_acordada=HOY + timedelta(days=9), hoy=HOY)
    db.commit()
    _recordar(db, u)
    _gasto_ia(monkeypatch, 3000, "Kiosco", "Santander", "Kiosco")
    _enviar(TEL, "gasté 3000 en el kiosco con santander")
    assert env[-1].endswith("\nOjo: Juan quedó en devolverte $50.000 hoy.")
    antes = _saldo(db, bot["santander"])
    _enviar(TEL, "ya me devolvió")
    assert env[-1].startswith("¿A qué cuenta entró?\n1. ")
    n = next(i for i, ln in enumerate(env[-1].split("\n")[1:], 1) if "Santander" in ln)
    _enviar(TEL, str(n))
    assert env[-1] == "Listo, anoté que Juan te devolvió $50.000.\nYa no te debe nada."
    assert _saldo(db, bot["santander"]) == antes + D("50000")
    assert {d.nombre: d.estado for d in _deudas(db)} == {
        "Juan": EstadoDeuda.SALDADA, "Ana": EstadoDeuda.ACTIVA
    }


def test_tx5_varios_pendientes_pregunta_quien(db, bot):
    """TX5: con más de uno pregunta quién; sin nada pendiente, el mensaje sigue su camino."""
    env, u = bot["enviados"], bot["usuario"]
    _enviar(TEL, "ya me devolvió")
    assert "devolvió" not in env[-1] and not _deudas(db)
    prestar(db, u, nombre="Juan", monto=D("50000"), fecha_acordada=HOY, hoy=HOY)
    prestar(db, u, nombre="Mi hermana", monto=D("8000"), fecha_acordada=HOY, hoy=HOY)
    db.commit()
    _enviar(TEL, "ya me lo devolvió")
    assert env[-1] == "¿Quién te devolvió?\n1. Juan $50.000\n2. Tu hermana $8.000"
    _enviar(TEL, "7")
    assert env[-1] == "Ese número no está en la lista. Elegí del 1 al 2."
    _enviar(TEL, "2")
    assert env[-1].startswith("¿A qué cuenta entró?")
    _enviar(TEL, "santander")
    assert env[-1] == "Listo, anoté que tu hermana te devolvió $8.000.\nYa no te debe nada."


def test_tx6_saldar_con_nombre_y_cuenta(db, bot):
    """TX6: "ya le devolví a Juan" propone todo lo que falta; con la cuenta va directo."""
    env, u = bot["enviados"], bot["usuario"]
    crear_deuda_persona(db, u, nombre="Juan", monto=D("30000"), hoy=HOY)
    db.commit()
    _enviar(TEL, "ya le devolví todo a juan desde santander")
    assert env[-1] == "¿Anoto que le devolviste $30.000 a Juan desde Santander?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que le devolviste $30.000 a Juan.\nYa no le debés nada."
    assert _deudas(db)[0].estado == EstadoDeuda.SALDADA
    _enviar(TEL, "Pedro me pagó todo lo que me debía")
    assert env[-1] == "No lo tenía anotado. Decime cuánto fue, así: _Pedro me devolvió 20000_."


def test_tx22_ya_lo_pague_con_tarjeta_y_cuotas(db, bot):
    """TX22: el resumen y las cuotas sin tarjeta que recordó no se anotan por acá."""
    env, u = bot["enviados"], bot["usuario"]

    def _aviso(**datos):
        db.add(Notificacion(
            id=uuid4(), usuario_id=u.id, tipo=TipoNotificacion.CUOTA_VENCE,
            nivel=NivelNotificacion.FINANCIERA_IMPORTANTE, mensaje="Vence.", canal_web=True,
            canal_whatsapp=True, enviada_whatsapp=True, archivada=False,
            datos_template={"recordatorio": {"fecha": "2026-12-23", **datos}},
        ))
        db.commit()

    _aviso(tipo="cuota", cuota_id=str(uuid4()), nombre="Heladera", numero_cuota=3)
    _enviar(TEL, "ya la pagué")
    assert env[-1] == "No hace falta que la anotes: la cuota 3 de Heladera sale sola el 23/12."
    _aviso(tipo="resumen_tarjeta", nombre="Visa Galicia")
    _enviar(TEL, "ya lo pagué")
    assert env[-1].startswith("¿Cuál pagaste?\n1. ")
    n = next(i for i, ln in enumerate(env[-1].split("\n")[1:], 1) if "Resumen" in ln)
    _enviar(TEL, str(n))
    assert env[-1] == "El pago del resumen se carga en miargentum.com, no por acá."
    assert not _tx(db)


def _prestamo(db, bot, dias=45, cuota=None, nombre="Galicia") -> Deuda:
    d = crear_prestamo(
        db, bot["usuario"], nombre=nombre, monto=D("600000"), cuotas=12,
        billetera_id=bot["pesos"].id, fecha=HOY - timedelta(days=dias), cuota=cuota, hoy=HOY,
    )
    db.commit()
    return d


def test_tx7_lo_que_sale_solo_no_se_anota(db, bot):
    """TX7: "ya la pagué" y "pagué la cuota del préstamo" avisan que sale sola; no duplican."""
    env, u = bot["enviados"], bot["usuario"]
    d = crear_prestamo(db, u, nombre="Galicia", monto=D("600000"), cuotas=12, cuota=D("65000"),
                       billetera_id=bot["pesos"].id, fecha=date(2026, 11, 23), hoy=HOY)
    db.commit()
    movs = len(d.movimientos)
    _enviar(TEL, "ya la pagué")
    assert env[-1] == (
        "No hace falta que la anotes: la cuota 1 de tu préstamo de Galicia sale sola el 23/12."
    )
    _enviar(TEL, "pagué la cuota del préstamo")
    assert env[-1] == (
        "No hace falta que la anotes: las cuotas de tu préstamo de Galicia salen solas.\n"
        "La próxima cuota es de $65.000 el 23/12."
    )
    assert len(_deudas(db)[0].movimientos) == movs and not _tx(db)


def test_tx8_cuota_que_no_se_pago_y_despues_si(db, bot):
    """TX8: "no pude pagar" la deja atrasada y devuelve el saldo; "pagué la cuota" la anota."""
    env = bot["enviados"]
    _prestamo(db, bot, cuota=D("65000"))
    antes = _saldo(db, bot["pesos"])
    _enviar(TEL, "no pude pagar la cuota del préstamo")
    assert env[-1] == "¿Anoto que no pagaste la cuota 1 de tu préstamo de Galicia: $65.000?"
    _enviar(TEL, "sí")
    assert env[-1] == (
        "Listo, la cuota 1 de tu préstamo de Galicia queda sin pagar.\n"
        "Cuando la pagues, decime _pagué la cuota del préstamo_."
    )
    assert abs(_saldo(db, bot["pesos"]) - antes - D("65000")) < D("0.05")
    _enviar(TEL, "no pagué la cuota 1 del préstamo")
    assert env[-1] == "La cuota 1 de tu préstamo de Galicia ya figura sin pagar."
    _enviar(TEL, "pagué 70 mil de la cuota del préstamo de galicia desde Santander")
    assert env[-1] == (
        "¿Anoto que pagaste la cuota 1 de tu préstamo de Galicia: $70.000 desde Santander?"
    )
    _enviar(TEL, "dale")
    assert env[-1] == (
        "Listo, anoté la cuota 1 de tu préstamo de Galicia: $70.000.\nSantander quedó en negativo.\n"
        "¿Tu banco te deja quedar en negativo?"
    )
    assert _saldo(db, bot["santander"]) == D("-20000")
    assert resumen_deudas(db, bot["usuario"].id, hoy=HOY).con_atraso == 0


def test_tx9_cuota_real(db, bot):
    """TX9: con la cuota real el préstamo deja de ser estimado, dicho directo o al pagar otra."""
    env = bot["enviados"]
    _prestamo(db, bot, dias=0)
    _enviar(TEL, "la cuota del préstamo es de 65 mil")
    assert env[-1].split("\n")[-1] == "¿Cambio la cuota de tu préstamo de Galicia a $65.000?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, la cuota de tu préstamo de Galicia es de $65.000."
    assert _deudas(db)[0].cuota_informada == D("65000.00")
    _enviar(TEL, "pagué 65 mil de la cuota del préstamo")
    assert env[-1].endswith("\nLa próxima cuota es de $65.000 el 21/01.")
    _enviar(TEL, "pagué 66 mil de la cuota del préstamo")
    assert env[-1] == (
        "No hace falta que la anotes: las cuotas de tu préstamo de Galicia salen solas.\n"
        "¿Cambio la cuota de tu préstamo de Galicia a $66.000?"
    )
    _enviar(TEL, "no")
    assert env[-1] == "Listo, no lo anoto."
    assert _deudas(db)[0].cuota_informada == D("65000.00")


def test_tx10_cancelar_el_prestamo(db, bot):
    """TX10: cancelar con el monto que dijo o con lo que falta; elige cuál si hay dos."""
    env = bot["enviados"]
    _prestamo(db, bot, dias=0)
    _prestamo(db, bot, dias=0, nombre="Banco Nación")
    _enviar(TEL, "cancelé el préstamo")
    assert env[-1] == "¿Qué préstamo?\n1. Galicia\n2. Banco Nación"
    _enviar(TEL, "nación")
    assert env[-1] == (
        "Según lo anotado, faltaba devolver $600.000.\n"
        "Si pagaste otro monto, decime _cancelé el préstamo con 400000_.\n"
        "¿Anoto que cancelaste tu préstamo de Banco Nación con $600.000 desde Galicia · Pesos?"
    )
    _enviar(TEL, "cancelé el préstamo de nación con 620 mil")
    assert env[-1] == (
        "¿Anoto que cancelaste tu préstamo de Banco Nación con $620.000 desde Galicia · Pesos?"
    )
    antes = _saldo(db, bot["pesos"])
    _enviar(TEL, "sí")
    assert env[-1] == (
        "Listo, anoté que cancelaste tu préstamo de Banco Nación con $620.000.\nNo salen más cuotas."
    )
    assert _saldo(db, bot["pesos"]) == antes - D("620000")
    assert {d.nombre: d.estado for d in _deudas(db)} == {
        "Galicia": EstadoDeuda.ACTIVA, "Banco Nación": EstadoDeuda.SALDADA
    }


# ---------------------------------------------------------------- perdonar


def test_tx11_perdonar_en_los_dos_sentidos(db, bot):
    """TX11: perdonar pasa a gasto (o ingreso) sin mover la cuenta; familia va a Ayuda familiar."""
    env, u = bot["enviados"], bot["usuario"]
    prestar(db, u, nombre="Mi hermana", monto=D("30000"), billetera_id=bot["santander"].id, hoy=HOY)
    crear_deuda_persona(db, u, nombre="Juan", monto=D("9000"), hoy=HOY)
    db.commit()
    antes = _saldo(db, bot["santander"])
    _enviar(TEL, "le perdono 10 mil a mi hermana")
    assert env[-1] == (
        "Se perdona todo lo que falta.\nPasa a ser un gasto de hoy, sin tocar tus cuentas.\n"
        "¿Anoto que le perdonaste $30.000 a tu hermana?"
    )
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que le perdonaste $30.000 a tu hermana.\nYa no te debe nada."
    assert _saldo(db, bot["santander"]) == antes
    gasto = db.execute(select(Transaccion).where(Transaccion.rol_deuda == "perdon")).scalar_one()
    assert db.get(Subcategoria, gasto.subcategoria_id).nombre == "Ayuda familiar"
    _enviar(TEL, "Juan me perdonó la deuda")
    assert env[-1] == "¿Anoto que Juan te perdonó $9.000?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que Juan te perdonó $9.000.\nYa no le debés nada."
    assert {d.estado for d in _deudas(db)} == {EstadoDeuda.PERDONADA}
    _enviar(TEL, "le perdono la deuda a Pedro")
    assert env[-1] == "No tenés nada anotado con Pedro."


def test_tx21_una_deuda_que_ya_venia(db, bot):
    """TX21: "Juan me debe 20 mil" la anota sin mover ninguna cuenta y suma a lo que ya había."""
    env = bot["enviados"]
    antes = _saldo(db, bot["pesos"])
    _enviar(TEL, "Juan me debe 20 mil de la cena")
    assert env[-1] == "¿Anoto que Juan te debe $20.000?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que Juan te debe $20.000."
    _enviar(TEL, "juan me debe 5 mil")
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que Juan te debe $5.000.\nEn total son $25.000."
    _enviar(TEL, "le debo 100 dólares a mi viejo")
    assert env[-1] == "¿Anoto que le debés US$100 a tu viejo?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, anoté que le debés US$100 a tu viejo."
    assert _saldo(db, bot["pesos"]) == antes and not _tx(db)
    assert [(d.nombre, d.moneda, d.billetera_id) for d in _deudas(db, SentidoDeuda.DEBES)] == [
        ("Mi viejo", Moneda.USD, None)
    ]


# ---------------------------------------------------------------- dividir un gasto


def test_tx12_dividir_el_ultimo_gasto(db, bot, monkeypatch):
    """TX12: "dividilo con Juan y Ana": tu parte queda como gasto y el resto te lo deben."""
    env = bot["enviados"]
    _enviar(TEL, "dividilo con Juan y Ana")
    assert env[-1] == "Decime cuál, así: _dividí la cena con Juan y Ana_."
    _gasto_ia(monkeypatch, 60000)
    _enviar(TEL, "gasté 60 mil en la cena con galicia")
    saldo = _saldo(db, bot["pesos"])
    _enviar(TEL, "dividilo con Juan y mi hermana")
    assert env[-1] == "Cena: $60.000.\n¿Lo divido con Juan y tu hermana: $20.000 cada uno?"
    assert armar_interactivo(env[-1])["action"]["buttons"][0]["reply"]["id"] == "k5|si"
    _enviar(TEL, "sí")
    assert env[-1] == (
        "Listo, tu parte de Cena es $20.000.\nTe deben su parte: Juan $20.000 y tu hermana $20.000."
    )
    assert _tx(db)[0].monto == D("20000.00") and _saldo(db, bot["pesos"]) == saldo
    assert sorted(d.nombre for d in _deudas(db, SentidoDeuda.TE_DEBEN)) == ["Juan", "Mi hermana"]
    _enviar(TEL, "borrá eso")
    assert env[-1] == "Las deudas no se borran por acá. Hacelo en miargentum.com"


def test_tx13_dividir_por_nombre_y_por_montos(db, bot, monkeypatch):
    """TX13: busca el gasto por su nombre y reparte los montos que dijo."""
    env = bot["enviados"]
    _gasto_ia(monkeypatch, 60000)
    _enviar(TEL, "gasté 60 mil en la cena con galicia")
    _gasto_ia(monkeypatch, 2000, "Kiosco", "Galicia", "Kiosco")
    _enviar(TEL, "gasté 2000 en el kiosco con galicia")
    _enviar(TEL, "dividí la cena con Juan 25 mil y Ana 5 mil")
    assert env[-1] == "Cena: $60.000.\n¿Lo divido: Juan $25.000 y Ana $5.000?"
    _enviar(TEL, "sí")
    assert env[-1] == (
        "Listo, tu parte de Cena es $30.000.\nTe deben su parte: Juan $25.000 y Ana $5.000."
    )
    _enviar(TEL, "dividí el asado con Juan")
    assert env[-1] == (
        "No encontré ese gasto. Mandámelo así: _gasté 60000 en la cena, dividilo con Juan y Ana_."
    )
    _enviar(TEL, "la mitad es de Juan y Ana")
    assert env[-1] == "Decime con quién, así: _dividilo con Juan y Ana_."
    _enviar(TEL, "dividí la cena con Juan 50 mil")
    assert env[-1] == "Tu parte tiene que ser mayor a 0. Si pagaste todo, anotalo como préstamo."


def test_tx14_gasto_y_division_en_un_mensaje(db, bot, monkeypatch):
    """TX14: anota el gasto y pregunta si lo divide, también si antes pidió la cuenta."""
    env = bot["enviados"]
    _gasto_ia(monkeypatch, 60000)
    _enviar(TEL, "gasté 60 mil en la cena con galicia, dividilo con Juan y Ana")
    assert env[-1] == (
        "Listo, anoté $60.000 en Restaurantes desde Galicia · Pesos.\n"
        "¿Lo divido con Juan y Ana: $20.000 cada uno?"
    )
    _enviar(TEL, "sí")
    assert env[-1].startswith("Listo, tu parte de Cena es $20.000.")
    # Con el gasto en propuesta: primero se confirma y después pregunta si lo divide
    r = _resp_grabacion(30000.0, "Restaurantes", "Asado", billetera="Galicia", confianza=0.5)
    _ia(monkeypatch, r)
    _enviar(TEL, "gasté 30 mil en el asado con galicia a medias con Pedro")
    assert env[-1] == "¿Anoto $30.000 en Restaurantes desde Galicia · Pesos?"
    _enviar(TEL, "sí")
    assert env[-1] == (
        "Listo, anoté $30.000 en Restaurantes desde Galicia · Pesos.\n"
        "¿Lo divido con Pedro: $15.000 cada uno?"
    )
    _enviar(TEL, "no")
    assert env[-1] == "Listo, no lo anoto."
    assert "Pedro" not in [d.nombre for d in _deudas(db)]
    # Pedirlo con el gasto todavía sin confirmar
    _enviar(TEL, "gasté 40 mil en el asado con galicia")
    _enviar(TEL, "dividilo con Pedro")
    assert env[-1] == "Primero contestá si anoto el gasto y después lo divido."
    _enviar(TEL, "sí")
    assert env[-1].endswith("\n¿Lo divido con Pedro: $15.000 cada uno?")
    # "dividí 60 mil de la pizza" sin que esté anotado: lo anota y pregunta
    _gasto_ia(monkeypatch, 24000, "Pizza")
    _enviar(TEL, "dividí 24 mil de la pizza con Ana")
    assert env[-1].endswith("\n¿Lo divido con Ana: $12.000 cada uno?")


# ---------------------------------------------------------------- "¿Qué era?"


def test_tx15_que_era_lo_que_me_debian(db, bot, monkeypatch):
    """TX15: si alguien le debe, "¿Qué era?" suma la opción 4 y deja de ser ingreso."""
    env, u = bot["enviados"], bot["usuario"]
    _ingreso_ia(monkeypatch, 20000)
    _enviar(TEL, "me transfirieron 20 mil a galicia")
    assert env[-1].endswith(
        "¿Qué era? 1) Me pagaron 2) Me devolvieron parte de un gasto 3) Solo pasó por mi cuenta"
    )
    _enviar(TEL, "era lo que me debía Pedro")
    assert env[-1] == (
        "Listo, es lo que te devolvió Pedro: no cuenta como ingreso.\nYa no te debe nada."
    )
    prestar(db, u, nombre="Juan", monto=D("50000"), hoy=HOY)
    db.commit()
    _enviar(TEL, "me transfirieron 20 mil a galicia")
    assert env[-1].endswith(
        "¿Qué era? 1) Me pagaron 2) Parte de un gasto 3) Pasó por mi cuenta 4) Me debían"
    )
    filas = bot["payloads"][-1]["interactive"]["action"]["sections"][0]["rows"]
    assert [f["title"] for f in filas] == [
        "Me pagaron", "Reintegro", "Pasó por mi cuenta", "Me debían esa plata"
    ]
    _enviar(TEL, "4")
    assert env[-1] == (
        "Listo, es lo que te devolvió Juan: no cuenta como ingreso.\nTe debe $30.000."
    )
    prestar(db, u, nombre="Ana", monto=D("5000"), hoy=HOY)
    db.commit()
    _enviar(TEL, "me transfirieron 20 mil a galicia")
    _enviar(TEL, "4")
    assert env[-1] == "¿Quién te devolvió?\n1. Juan $30.000\n2. Ana $5.000"
    _enviar(TEL, "1")
    assert env[-1].endswith("Te debe $10.000.")
    assert not _tx(db, TipoTransaccion.INGRESO)


# ---------------------------------------------------------------- descubierto


def _dejar_en_negativo(db, bot, monkeypatch, cuenta="Santander", monto=80000):
    _gasto_ia(monkeypatch, monto, "Kiosco", cuenta, "Kiosco")
    _enviar(TEL, f"gasté {monto} en el kiosco con {cuenta}")


def test_tx16_descubierto_si(db, bot, monkeypatch):
    """TX16: al quedar en negativo pregunta una vez; Sí anota el descubierto."""
    env = bot["enviados"]
    _dejar_en_negativo(db, bot, monkeypatch)
    assert env[-1] == (
        "Listo, anoté $80.000 en Kiosco desde Santander.\nSantander quedó en negativo.\n"
        "¿Tu banco te deja quedar en negativo?"
    )
    botones = bot["payloads"][-1]["interactive"]["action"]["buttons"]
    assert [b["reply"]["title"] for b in botones] == ["Sí", "No", "No sé"]
    assert traducir_id_a_texto(botones[2]["reply"]["id"], "No sé") == "no sé"
    _enviar(TEL, "sí")
    assert env[-1] == (
        "Listo, lo tengo en cuenta.\nEstás usando $30.000 del descubierto de Santander.\n"
        "Todavía no hay datos para estimar cuánto cuesta."
    )
    assert [d.tipo for d in _deudas(db)] == [TipoDeuda.DESCUBIERTO]
    _dejar_en_negativo(db, bot, monkeypatch, monto=1000)
    assert "\nSantander quedó en negativo." in env[-1] and "¿Tu banco" not in env[-1]


@pytest.mark.parametrize("respuesta, guardada", [("no", "no"), ("no sé", "no_se")])
def test_tx17_descubierto_no_y_no_se(db, bot, monkeypatch, respuesta, guardada):
    """TX17: No o No sé avisa que falta anotar algo y no vuelve a preguntar."""
    env = bot["enviados"]
    _dejar_en_negativo(db, bot, monkeypatch)
    _enviar(TEL, respuesta)
    assert env[-1] == (
        "Entonces seguramente falta anotar algo en Santander.\n"
        "Podés poner cuánto tiene hoy en miargentum.com"
    )
    db.expire_all()
    assert db.get(Billetera, bot["santander"].id).descubierto == guardada
    assert not _deudas(db)


def test_tx18_descubierto_sin_contestar_y_otras_cuentas(db, bot, monkeypatch):
    """TX18: si no contesta no repite en 30 días; una billetera virtual nunca pregunta."""
    env = bot["enviados"]
    _dejar_en_negativo(db, bot, monkeypatch)
    _enviar(TEL, "borrá eso")
    assert env[-1] == "¿Borro $80.000 en Kiosco desde Santander?"
    _enviar(TEL, "no")
    _dejar_en_negativo(db, bot, monkeypatch, monto=1000)
    assert "\nSantander quedó en negativo." in env[-1] and "¿Tu banco" not in env[-1]
    _dejar_en_negativo(db, bot, monkeypatch, "Mercado Pago", 400000)
    assert "\nMercado Pago · Disponible quedó en negativo." in env[-1]
    assert "te deja quedar" not in env[-1]


def test_tx23_una_sola_pregunta_por_mensaje(db, bot):
    """TX23: si la respuesta ya trae una pregunta, la del descubierto no se suma."""
    bot["santander"].saldo_actual = D("-5000")
    db.commit()
    ctx = SimpleNamespace(usuario=bot["usuario"], db=db, dividir_con=None, wamid=None)
    ahora = datetime.now(timezone.utc)
    with whatsapp_service.buzon_de_respuesta(TEL):
        whatsapp_service.enviar_whatsapp(TEL, "Santander quedó en negativo.\n¿Lo anoto?")
        assert agregar_preguntas_deudas(ctx, ahora) is False
    assert bot["enviados"][-1] == "Santander quedó en negativo.\n¿Lo anoto?"
    with whatsapp_service.buzon_de_respuesta(TEL):
        whatsapp_service.enviar_whatsapp(TEL, "Santander quedó en negativo.")
        assert agregar_preguntas_deudas(ctx, ahora) is True
    assert bot["enviados"][-1].endswith("\n¿Tu banco te deja quedar en negativo?")


# ---------------------------------------------------------------- ¿me lo puedo permitir? y textos


def test_tx19_peso_de_las_cuotas(db, bot):
    """TX19: la línea del peso de las cuotas también sale por WhatsApp, partida en dos."""
    linea = (
        "Con esta compra, las cuotas del mes que viene serían el 42% de lo que te entra. "
        "Lo recomendable es no pasar del 35%."
    )
    r = {"titulo": "Te entra justo", "lineas_plan": ["Son 6 cuotas de $100.000."],
         "linea_principal": "Te quedarían solo $50.000 por mes después de tus gastos de siempre."}
    sin = armar_respuesta_permitirse(r, {})
    con = armar_respuesta_permitirse({**r, "linea_peso_cuotas": linea}, {})
    assert con == sin + "\n" + linea.replace("entra. ", "entra.\n")
    assert problemas_texto_wpp(con) == []


def test_tx20_los_errores_hablan_como_el_bot():
    """TX20: los errores que puede mandar el bot dicen "cuenta" y cumplen las reglas."""
    from app.routers.whatsapp.deudas_wpp import texto_error

    posibles = (
        errores.CUENTA_MONEDA, errores.CUENTA_INVERSION, errores.CUENTA_ARCHIVADA,
        errores.CUOTA_IMPOSIBLE, errores.CUOTA_YA_PAGA, errores.CUOTA_NO_PAGA, errores.YA_CERRADA,
        errores.NO_SE_REPARTE, errores.GASTO_CON_TARJETA, errores.PARTE_PROPIA,
        errores.PERSONA_REPETIDA, errores.MONTOS_INCOMPLETOS, errores.SOLO_INGRESO,
        errores.YA_ES_DE_DEUDA, errores.NADA_QUE_PERDONAR, errores.NO_EXISTE_DEUDA,
        errores.SOLO_BANCO_DESCUBIERTO,
    )
    for e in posibles:
        texto = texto_error(errores.ErrorDeuda(e))
        assert problemas_texto_wpp(texto) == [], texto
    assert Moneda.ARS.value == "ARS"
