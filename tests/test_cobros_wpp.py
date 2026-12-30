# -*- coding: utf-8 -*-
"""
Pruebas de los flujos de cobros por WhatsApp (sueldos S5, cobros_wpp y cobros_avisos_wpp).

Verifica paridad con la web (calcular_fin_de_mes, cobros_persona_service, preguntas_cobro),
0 movimientos en atrasos, no repetición de "¿Ya cobraste?", preservación de operaciones a
medias, aviso "Arrancó tu mes nuevo.", botones interactivos y reglas de textos.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import sqlite3
import uuid

import pytest
from sqlalchemy import event, func, select

from app.core.config import settings
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.respuesta_cobro import RespuestaCobro
from app.models.subcategoria import Subcategoria
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import CicloTipo
from app.schemas.cobros import (
    CobroDichoIn,
    CobroPatchRequest,
    CobrosFormaRequest,
    RespuestaPreguntaIn,
)
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    ajuste_saldo_service,
    cobros_persona_service,
    dias_habiles_service,
    fin_de_mes_service,
    preguntas_cobro_service,
    transaccion_service,
    whatsapp_service,
    wpp_interactivos,
)
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _enviar,
    _escenario,
    _ia,
    _entorno_seguro,
    db_fixture,
)

_ = (_FIXTURES, _entorno_seguro, db_fixture)

HOY = date(2026, 12, 21)
MILLON = Decimal("1000000")
NADA = {
    "intent": "desconocido",
    "entidades": {},
    "confianza": 1.0,
    "respuesta_usuario": "No te entendí.",
}


@pytest.fixture(autouse=True)
def _feriados_fijos():
    prev = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2030):
        dias_habiles_service._feriados_cache[anio] = [f for f in FERIADOS if f.year == anio]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(prev)


def _hora_exacta(_mapper, _conexion, tx) -> None:
    if tx.fecha_creacion is None:
        tx.fecha_creacion = datetime.now(timezone.utc)


@pytest.fixture(name="bot")
def bot_fixture(db, monkeypatch):
    """Escenario de V4a, hoy fijo, IA que no entiende nada y PF vigente (sin aviso PF)."""
    esc = _escenario(db)
    esc["pf"].pf_fecha_vencimiento = date(2027, 3, 10)
    db.commit()
    fijar_hoy(monkeypatch, HOY)
    _ia(monkeypatch, NADA)
    # SQLite: UUID en consultas de texto, y hora de alta con microsegundos como PostgreSQL
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    event.listen(Transaccion, "before_insert", _hora_exacta)
    # Se captura lo que sale a Meta: el mensaje entero, con su aviso al pie
    enviados: list[str] = []
    esc["payloads"] = []

    def _capturar(numero, payload, texto="", **_kw):
        enviados.append(texto)
        esc["payloads"].append(payload)
        return True

    monkeypatch.setattr(whatsapp_service, "_enviar_registrado", _capturar)
    esc["enviados"] = enviados
    yield esc
    event.remove(Transaccion, "before_insert", _hora_exacta)


def _textos_ok(enviados: list[str]) -> None:
    for t in enviados:
        assert problemas_texto_wpp(t) == [], (t, problemas_texto_wpp(t))


def _cant_txs(db, usuario_id) -> int:
    db.expire_all()
    return int(
        db.scalar(select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario_id))
        or 0
    )


def _cat_sub(db, cat_nombre: str, sub_nombre: str | None = None, tipo=TipoCategoria.INGRESO):
    cat = db.query(Categoria).filter(Categoria.nombre == cat_nombre, Categoria.tipo == tipo).one()
    if sub_nombre is None:
        return cat.id, None
    sub = (
        db.query(Subcategoria)
        .filter(Subcategoria.categoria_id == cat.id, Subcategoria.nombre == sub_nombre)
        .one()
    )
    return cat.id, sub.id


def _alta_sueldo(db, usuario, cuenta: Billetera, fecha: date, monto: Decimal = MILLON) -> None:
    cat_id, sub_id = _cat_sub(db, "Trabajo", "Sueldo")
    transaccion_service.crear_transaccion(
        db,
        usuario.id,
        TransaccionCreate(
            tipo=TipoTransaccion.INGRESO,
            monto=monto,
            moneda=cuenta.moneda,
            fecha=fecha,
            descripcion="Sueldo",
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            billetera_id=cuenta.id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
        ),
    )


def _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target: date = date(2026, 12, 8)) -> None:
    """Carga 6 sueldos el 5 (margen 0..+2) y fija hoy para tener cobro pendiente."""
    u = bot["usuario"]
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    for f in (
        date(2026, 6, 5), date(2026, 7, 6), date(2026, 8, 5),
        date(2026, 9, 7), date(2026, 10, 5), date(2026, 11, 6),
    ):
        _alta_sueldo(db, u, bot["pesos"], f, MILLON)
    cobros_persona_service.guardar_forma(
        db, u,
        CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla="5")], mes="siempre"),
        hoy=date(2026, 11, 20),
    )
    fijar_hoy(monkeypatch, hoy_target)


# ---------------------------------------------------------------- 1. cuando y paridad con web


def test_cuando_sin_datos_y_con_rango_y_paridad_web(db, bot, monkeypatch):
    env = bot["enviados"]
    _enviar(TEL, "¿cuándo cobro?")
    assert env[-1] == (
        "Todavía no sé cuándo cobrás.\n"
        "Contame, por ejemplo: _cobro del 1 al 10_."
    )

    # Configurar sueldo con historia y comparar exactamente contra calcular_fin_de_mes
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 2))
    r_web = fin_de_mes_service.calcular_fin_de_mes(db, bot["usuario"], hoy=date(2026, 12, 2))
    assert r_web.proximo_ingreso == date(2026, 12, 5)
    assert r_web.libre_hasta_cobro is not None

    _enviar(TEL, "¿cuándo cobro?")
    assert env[-1] == (
        "Tu próximo cobro es el 5/12, en 3 días.\n"
        "Hasta ese día te quedan $1.470.000 libres."
    )
    assert f"{r_web.proximo_ingreso.day}/{r_web.proximo_ingreso.month}" in env[-1]
    assert "1.470.000" in env[-1]
    _textos_ok(env)


def test_cuando_sin_fecha_fija_y_atrasado(db, bot, monkeypatch):
    env = bot["enviados"]
    u = bot["usuario"]
    cobros_persona_service.guardar_forma(
        db, u, CobrosFormaRequest(cobros=[CobroDichoIn(forma="sin_fecha")], mes="siempre"), hoy=HOY
    )
    _enviar(TEL, "cuando cobro")
    assert env[-1] == "Cobrás sin fecha fija, así que no tengo una fecha."

    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))
    _enviar(TEL, "cuanto falta para cobrar")
    assert env[-1] == (
        "Tu cobro del 5/12 todavía no entró.\n"
        "Cuando cobres, contame, así: _cobré 850 mil ayer_."
    )
    _textos_ok(env)


# ---------------------------------------------------------------- 2. forma


def test_configurar_forma_confirmar_igual_y_corregir(db, bot):
    env = bot["enviados"]
    _enviar(TEL, "cobro del 1 al 10")
    assert env[-1] == "¿Cobrás entre el 1 y el 10?"
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, guardé que cobrás entre el 1 y el 10."

    _enviar(TEL, "cobro del 1 al 10")
    assert env[-1] == "Ya lo tengo así: cobrás entre el 1 y el 10."

    _enviar(TEL, "cobro el 5")
    assert env[-1] == "Ahora tengo Cobro: entre el 1 y el 10.\n¿Cobrás el 5 de cada mes?"
    _enviar(TEL, "no, el 6")
    assert env[-1] == "Ahora tengo Cobro: entre el 1 y el 10.\n¿Cobrás el 6 de cada mes?"
    _enviar(TEL, "no")
    assert env[-1] == "Listo, lo dejo como estaba."
    _textos_ok(env)


# ---------------------------------------------------------------- 3. varios


def test_varios_trabajos_una_pregunta_por_vez(db, bot):
    env = bot["enviados"]
    _enviar(TEL, "tengo dos trabajos")
    assert env[-1] == "Contame cómo cobrás el primero, así: _cobro del 1 al 10_."

    _enviar(TEL, "no entiendo")
    assert env[-1] == "No te entendí. Contame así: _cobro del 1 al 10_ o _cobro los viernes_."

    _enviar(TEL, "del 1 al 10")
    assert env[-1] == (
        "El primero, entre el 1 y el 10.\n"
        "Contame cómo cobrás el segundo, así: _cobro los viernes_."
    )

    _enviar(TEL, "los viernes")
    assert env[-1] == (
        "El segundo, todos los viernes.\n"
        "¿Con cuál arranca tu mes?\n"
        "1. El primero\n"
        "2. Siempre el mismo día"
    )

    _enviar(TEL, "1")
    assert env[-1] == "Listo, guardé tus dos cobros.\nTu mes arranca cuando cobrás."
    resp = cobros_persona_service.obtener_cobros(db, bot["usuario"], hoy=HOY)
    assert len(resp.cobros) == 2

    _enviar(TEL, "tengo dos trabajos")
    assert env[-1].startswith("Ya tengo anotados estos:\n- ")
    _textos_ok(env)


# ---------------------------------------------------------------- 4. todavia_no (0 movimientos)


def test_me_deben_y_todavia_no_cero_movimientos(db, bot, monkeypatch):
    env = bot["enviados"]
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))
    antes = _cant_txs(db, bot["usuario"].id)

    _enviar(TEL, "me deben la quincena")
    assert env[-1] == (
        "Listo, no anoté nada.\n"
        "Cuando cobres, contame, así: _cobré 850 mil ayer_."
    )
    assert _cant_txs(db, bot["usuario"].id) == antes
    assert preguntas_cobro_service.obtener_pregunta(
        db, bot["usuario"], hoy=date(2026, 12, 8), solo_cobro=True
    ) is None

    _enviar(TEL, "todavía no cobré")
    assert _cant_txs(db, bot["usuario"].id) == antes

    _enviar(TEL, "este mes no cobro")
    assert env[-1] == "Listo, no anoté nada."
    assert _cant_txs(db, bot["usuario"].id) == antes
    _textos_ok(env)


# ---------------------------------------------------------------- 5, 6 y 7. parte y monto_falta


def test_parte_y_monto_falta_usan_alta_sin_ia(db, bot, monkeypatch):
    env = bot["enviados"]
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))
    antes = _cant_txs(db, bot["usuario"].id)

    _enviar(TEL, "me pagaron la mitad, 400 mil")
    assert env[-1] == "Listo, anoté un ingreso de $400.000 en Galicia · Pesos (Sueldo)."
    assert _cant_txs(db, bot["usuario"].id) == antes + 1

    # Ahora sin monto: pregunta cuánto te pagaron y cancela con "no sé"
    _enviar(TEL, "cobré")
    assert env[-1] == "¿Cuánto cobraste?"
    _enviar(TEL, "no sé")
    assert env[-1] == "Listo, no lo anoto."
    _textos_ok(env)


# ---------------------------------------------------------------- 8. adelanto y vale


def test_adelanto_sin_monto_y_vale_dudoso(db, bot):
    env = bot["enviados"]
    _enviar(TEL, "me dieron un adelanto")
    assert env[-1] == "¿De cuánto fue el adelanto?"
    _enviar(TEL, "200 mil")
    assert env[-1].startswith("¿A qué cuenta entró?\n1. ")

    _enviar(TEL, "cancelar")
    _enviar(TEL, "me dieron un vale de 50 mil")
    assert env[-1] == "¿Es un adelanto de sueldo de $50.000?"
    _enviar(TEL, "sí")
    assert env[-1].startswith("¿A qué cuenta entró?\n1. ")
    _textos_ok(env)


# ---------------------------------------------------------------- 9, 10, 11 y 12


def test_termino_y_arranque_y_precio(db, bot, monkeypatch):
    env = bot["enviados"]
    u = bot["usuario"]
    cobros_persona_service.guardar_forma(
        db, u,
        CobrosFormaRequest(cobros=[CobroDichoIn(nombre="Sueldo", forma="mes", regla="5")], mes="siempre"),
        hoy=HOY,
    )

    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _enviar(TEL, "que mi mes arranque cuando cobro")
    assert env[-1].endswith("\n¿Querés que arranque cuando cobrás?")
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, tu mes arranca cuando cobrás."
    _enviar(TEL, "que mi mes arranque cuando cobro")
    assert env[-1] == "Tu mes ya arranca cuando cobrás."

    _enviar(TEL, "que arranque siempre el 1")
    assert env[-1].endswith("\n¿Querés que arranque siempre el 1 de cada mes?")
    _enviar(TEL, "sí")
    assert env[-1] == "Listo, tu mes arranca siempre el 1."
    db.refresh(u)
    assert u.ciclo_tipo == CicloTipo.DIA_FIJO and u.ciclo_valor == "1"

    _enviar(TEL, "cambié de trabajo")
    assert env[-1] == "¿Ya no cobrás esto: Sueldo, el 5 de cada mes?"
    _enviar(TEL, "sí")
    assert env[-1] == (
        "Listo, ya no lo espero.\n"
        "Contame cómo cobrás ahora, así: _cobro del 1 al 10_."
    )

    _enviar(TEL, "cobro 500 por el corte")
    assert env[-1] == "¿Anoto que cobraste $500?"
    _enviar(TEL, "no")
    assert env[-1] == "Listo, no lo anoto."
    _textos_ok(env)


# ---------------------------------------------------------------- avisos al pie y operación a medias


def test_ya_cobraste_no_se_repite_ni_junto_con_otro_aviso(db, bot, monkeypatch):
    env = bot["enviados"]
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))

    gasto_ia = {
        "intent": "registrar_transaccion",
        "confianza": 0.98,
        "slot_filling": False,
        "respuesta_usuario": "",
        "entidades": {
            "tipo": "egreso",
            "monto": 5000,
            "moneda": "ARS",
            "categoria": "Alimentación > Kiosco",
            "descripcion": "Kiosco",
            "billetera_origen": "Santander",
        },
    }
    _ia(monkeypatch, gasto_ia)

    # 1. Primer gasto -> sale "¿Ya cobraste?" al pie
    _enviar(TEL, "gasté 5000 en el kiosco con Santander")
    assert env[-1] == (
        "Listo, anoté $5.000 en Kiosco desde Santander.\n"
        "¿Ya cobraste? Si querés, contame: _cobré 850 mil ayer_."
    )

    # 2. Segundo gasto -> NO sale de nuevo por el mismo cobro
    gasto_ia2 = {
        **gasto_ia,
        "entidades": {**gasto_ia["entidades"], "monto": 3000, "descripcion": "Pan"},
    }
    _ia(monkeypatch, gasto_ia2)
    _enviar(TEL, "gasté 3000 en el kiosco con Santander")
    assert "¿Ya cobraste?" not in env[-1]
    assert env[-1] == "Listo, anoté $3.000 en Kiosco desde Santander."

    # 3. Otro aviso activo (plazo fijo vencido) impide "¿Ya cobraste?"
    bot["pf"].pf_fecha_vencimiento = date(2026, 12, 1)
    db.commit()
    db.query(RespuestaCobro).delete()
    db.commit()
    gasto_ia3 = {
        **gasto_ia,
        "entidades": {**gasto_ia["entidades"], "monto": 4000, "descripcion": "Café"},
    }
    _ia(monkeypatch, gasto_ia3)
    _enviar(TEL, "gasté 4000 en el kiosco con Santander")
    assert "plazo fijo" in env[-1].lower()
    assert "¿Ya cobraste?" not in env[-1]
    _textos_ok(env)


def test_operacion_a_medias_no_se_pierde_al_contestar_cobro(db, bot, monkeypatch):
    env = bot["enviados"]
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))

    # Quitar cuenta principal para que el gasto pregunte de qué cuenta salió
    bot["pesos"].es_principal = False
    db.commit()

    gasto_ok = {
        "intent": "registrar_transaccion",
        "confianza": 0.98,
        "slot_filling": False,
        "respuesta_usuario": "",
        "entidades": {
            "tipo": "egreso",
            "monto": 5000,
            "moneda": "ARS",
            "categoria": "Alimentación > Kiosco",
            "descripcion": "Kiosco",
            "billetera_origen": "Santander",
        },
    }
    _ia(monkeypatch, gasto_ok)
    _enviar(TEL, "gasté 5000 en el kiosco con Santander")
    assert "¿Ya cobraste?" in env[-1]

    # Ahora un gasto sin cuenta -> abre slot_filling de cuenta
    gasto_sin_cuenta = {
        **gasto_ok,
        "entidades": {
            "tipo": "egreso",
            "monto": 7000,
            "moneda": "ARS",
            "categoria": "Alimentación > Kiosco",
            "descripcion": "Kiosco",
        },
    }
    _ia(monkeypatch, gasto_sin_cuenta)
    _enviar(TEL, "gasté 7000 en el kiosco")
    assert env[-1].startswith("¿De qué cuenta salió?\n1. ")

    # Contesta "todavía no" a "¿Ya cobraste?" -> NO pierde el gasto a medias
    _enviar(TEL, "todavía no")
    assert env[-1] == (
        "Listo, no anoté nada.\n"
        "Cuando cobres, contame, así: _cobré 850 mil ayer_.\n"
        "La pregunta de arriba sigue en pie."
    )

    # Ahora elige la cuenta 1 y completa el gasto de $7.000
    _enviar(TEL, "1")
    assert env[-1].startswith("Listo, anoté $7.000 en Kiosco desde ")
    _textos_ok(env)


def test_mes_nuevo_al_anotar_sueldo_e_interactivos(db, bot, monkeypatch):
    env = bot["enviados"]
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))
    u = bot["usuario"]
    resp = cobros_persona_service.obtener_cobros(db, u, hoy=date(2026, 12, 8))
    cobros_persona_service.editar_cobro(
        db, u, resp.cobros[0].id,
        CobroPatchRequest(arranca_mes=True),
        hoy=date(2026, 12, 8),
    )

    # Contesta "cobré" -> "1000000" -> usa alta (sin IA) y dispara "Arrancó tu mes nuevo."
    _enviar(TEL, "cobré")
    assert env[-1] == "¿Cuánto cobraste?"
    _enviar(TEL, "1000000")
    assert env[-1] == (
        "Listo, anoté un ingreso de $1.000.000 en Galicia · Pesos (Sueldo).\n"
        "Arrancó tu mes nuevo."
    )
    _textos_ok(env)

    # Botones Sí/No para las 4 preguntas nuevas
    for q in (
        "¿Cobrás el 5 de cada mes?",
        "¿Ya no cobrás esto: Sueldo, el 5 de cada mes?",
        "¿Ya cobraste? Si querés, contame: _cobré 850 mil ayer_.",
        "¿Es un adelanto de sueldo de $50.000?",
    ):
        bloque = wpp_interactivos.armar_interactivo(q)
        assert bloque is not None and bloque["type"] == "button"


def test_ya_cobraste_respondida_en_web_no_rompe(db, bot, monkeypatch):
    env = bot["enviados"]
    _preparar_sueldo_esperado(db, bot, monkeypatch, hoy_target=date(2026, 12, 8))
    gasto_ia = {
        "intent": "registrar_transaccion",
        "confianza": 0.98,
        "slot_filling": False,
        "respuesta_usuario": "",
        "entidades": {
            "tipo": "egreso", "monto": 2000, "moneda": "ARS",
            "categoria": "Alimentación > Kiosco", "descripcion": "Kiosco",
            "billetera_origen": "Santander",
        },
    }
    _ia(monkeypatch, gasto_ia)
    _enviar(TEL, "gasté 2000 en el kiosco con Santander")
    assert "¿Ya cobraste?" in env[-1]

    # La persona contesta en la web antes de responder en WhatsApp
    preg = preguntas_cobro_service.obtener_pregunta(
        db, bot["usuario"], hoy=date(2026, 12, 8), solo_cobro=True
    )
    assert preg is not None
    preguntas_cobro_service.responder(
        db, bot["usuario"], preg.id,
        RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8),
    )

    _enviar(TEL, "todavía no")
    assert env[-1] == (
        "Listo, no anoté nada.\n"
        "Cuando cobres, contame, así: _cobré 850 mil ayer_."
    )
    _textos_ok(env)


def test_solo_cobro_saltea_lista_saldo_y_otras_preguntas(db, bot, monkeypatch):
    """obtener_pregunta(solo_cobro=True) devuelve None antes de crear fila si toca lista saldo."""
    u = bot["usuario"]
    cta = bot["pesos"]
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    cat_id, sub_s = _cat_sub(db, "Trabajo", "Sueldo")
    _, sub_f = _cat_sub(db, "Trabajo", "Freelance y changas")
    for mes in (7, 8, 9, 10, 11):
        for dia, monto, sub in ((1, Decimal("300000"), sub_s), (5, Decimal("400000"), sub_f)):
            transaccion_service.crear_transaccion(
                db, u.id,
                TransaccionCreate(
                    tipo=TipoTransaccion.INGRESO, monto=monto, moneda=cta.moneda,
                    fecha=date(2026, mes, dia), descripcion="Cobro",
                    categoria_id=cat_id, subcategoria_id=sub,
                    billetera_id=cta.id, metodo_pago=MetodoPago.TRANSFERENCIA,
                ),
            )
    fijar_hoy(monkeypatch, date(2026, 12, 7))
    db.refresh(cta)
    ajuste_saldo_service.registrar_control(db, u.id, cta.id, cta.saldo_actual + Decimal("700000"))

    antes = int(db.scalar(select(func.count(RespuestaCobro.id))) or 0)
    assert preguntas_cobro_service.obtener_pregunta(
        db, u, hoy=date(2026, 12, 7), solo_cobro=True
    ) is None
    despues = int(db.scalar(select(func.count(RespuestaCobro.id))) or 0)
    assert despues == antes

    # Sin solo_cobro el camino es el de siempre (devuelve la lista)
    preg_web = preguntas_cobro_service.obtener_pregunta(db, u, hoy=date(2026, 12, 7))
    assert preg_web is not None and preg_web.varias is True
