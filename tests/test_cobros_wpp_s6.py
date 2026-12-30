# -*- coding: utf-8 -*-
"""Pruebas de los cuatro arreglos de cobros por WhatsApp (sueldos S6)."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.respuesta_cobro import RespuestaCobro
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import CicloTipo
from app.routers.whatsapp.cobros_texto_wpp import leer_monto_dudoso
from app.schemas.cobros import CobroPatchRequest
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    ai_service,
    cobros_persona_service,
    preguntas_cobro_service,
    transaccion_service,
)
from app.services.wpp_interactivos import armar_interactivo
from tests.test_cobros_wpp import (
    NADA,
    TEL,
    _alta_sueldo,
    _cat_sub,
    _entorno_seguro,
    _enviar,
    _feriados_fijos,
    _ia,
    bot_fixture,
    db_fixture,
    fijar_hoy,
)
from tests.test_cobros_wpp_charlas import _ia_simple
from tests.test_cobros_wpp_correcciones_s5 import (
    CUANTO,
    _bien_escritos,
    _guardar_cobros,
    _mes,
)
from tests.test_cobros_wpp_revision_s5 import (
    GASTO,
    HOY,
    _montos,
    _pie,
    _respondida,
)

_ = (_entorno_seguro, _feriados_fijos, bot_fixture, db_fixture)

LISTA_CUAL = "¿Cuál cobraste?\n1. Alquileres\n2. Sueldo\n3. Es otro cobro"


def _dos_cobros_aprendidos(db, bot, monkeypatch, dia_sueldo: int = 5):
    """Carga 6 alquileres el 4 y 6 sueldos el `dia_sueldo`, sin filas en cobros_persona."""
    u = bot["usuario"]
    cat_alq, sub_alq = _cat_sub(db, "Inversiones", "Alquileres")
    cat_sue, sub_sue = _cat_sub(db, "Trabajo", "Sueldo")
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    for mes in range(6, 12):
        transaccion_service.crear_transaccion(
            db,
            u.id,
            TransaccionCreate(
                tipo=TipoTransaccion.INGRESO,
                monto=Decimal("300000"),
                moneda="ARS",
                fecha=date(2026, mes, 4),
                descripcion="Alquiler",
                categoria_id=cat_alq,
                subcategoria_id=sub_alq,
                billetera_id=bot["pesos"].id,
                metodo_pago=MetodoPago.TRANSFERENCIA,
            ),
        )
        _alta_sueldo(db, u, bot["pesos"], date(2026, mes, dia_sueldo), Decimal("1000000"))
    fijar_hoy(monkeypatch, HOY)
    return (cat_alq, sub_alq), (cat_sue, sub_sue)


def _pie_dos(db, bot, monkeypatch, dia_sueldo: int = 5):
    cats = _dos_cobros_aprendidos(db, bot, monkeypatch, dia_sueldo=dia_sueldo)
    _ia(monkeypatch, deepcopy(GASTO))
    _enviar(TEL, "gasté 5000 en el kiosco con Santander")
    assert "¿Ya cobraste?" in bot["enviados"][-1]
    _ia(monkeypatch, NADA)
    return cats


def _ingresos(db) -> list[Transaccion]:
    db.expire_all()
    return list(
        db.scalars(
            select(Transaccion)
            .where(Transaccion.tipo == TipoTransaccion.INGRESO)
            .order_by(Transaccion.fecha_creacion.asc(), Transaccion.id.asc())
        )
    )


# ---------------------------------------------------------------- A. "¿Cuál cobraste?"


@pytest.mark.parametrize("dia_sueldo", [5, 10])
@pytest.mark.parametrize("eleccion", ["2", "sueldo", "el sueldo"])
def test_a_cual_cobraste_elige_sueldo_y_deja_alquiler_abierto(
    db, bot, monkeypatch, dia_sueldo, eleccion
):
    (_, sub_alq), (cat_sue, sub_sue) = _pie_dos(db, bot, monkeypatch, dia_sueldo=dia_sueldo)
    antes = len(_ingresos(db))

    _enviar(TEL, "900 mil")
    assert bot["enviados"][-1] == LISTA_CUAL
    assert armar_interactivo(bot["enviados"][-1]) is not None
    assert len(_ingresos(db)) == antes

    _enviar(TEL, eleccion)
    assert bot["enviados"][-1] == (
        "Listo, anoté un ingreso de $900.000 en Galicia · Pesos (Sueldo)."
    )
    despues = _ingresos(db)
    assert len(despues) == antes + 1
    nuevo = despues[-1]
    assert nuevo.monto == Decimal("900000")
    assert nuevo.categoria_id == cat_sue
    assert nuevo.subcategoria_id == sub_sue

    db.expire_all()
    filas_alq = [
        r for r in db.scalars(select(RespuestaCobro)) if str(sub_alq) in (r.clave or "")
    ]
    assert len(filas_alq) == 1
    assert filas_alq[0].respuesta is None
    preg_alq = preguntas_cobro_service.obtener_pregunta(
        db, bot["usuario"], hoy=HOY, solo_cobro=True
    )
    assert preg_alq is not None and preg_alq.id == filas_alq[0].id
    _bien_escritos(bot)


def test_a_es_otro_cobro_fuera_y_cancelar(db, bot, monkeypatch):
    _pie_dos(db, bot, monkeypatch, dia_sueldo=5)
    antes = len(_ingresos(db))

    _enviar(TEL, "900 mil")
    assert bot["enviados"][-1] == LISTA_CUAL
    _enviar(TEL, "9")
    assert bot["enviados"][-1] == "Ese número no está en la lista. Elegí del 1 al 3."
    assert len(_ingresos(db)) == antes

    _enviar(TEL, "no")
    assert bot["enviados"][-1] == "Listo, no lo anoto."
    assert len(_ingresos(db)) == antes
    assert _respondida(db) == []
    _bien_escritos(bot)


def test_a_es_otro_cobro_no_contesta_ninguna_pregunta(db, bot, monkeypatch):
    _pie_dos(db, bot, monkeypatch, dia_sueldo=5)
    _enviar(TEL, "900 mil")
    assert bot["enviados"][-1] == LISTA_CUAL

    monkeypatch.setattr(ai_service, "procesar_mensaje", _ia_simple)
    _enviar(TEL, "3")
    assert _respondida(db) == []
    _bien_escritos(bot)


def test_a_si_y_despues_900_mil_tambien_pregunta_cual(db, bot, monkeypatch):
    (_, sub_alq), (cat_sue, sub_sue) = _pie_dos(db, bot, monkeypatch, dia_sueldo=5)
    antes = len(_ingresos(db))

    _enviar(TEL, "sí")
    assert bot["enviados"][-1] == CUANTO
    _enviar(TEL, "900 mil")
    assert bot["enviados"][-1] == LISTA_CUAL

    _enviar(TEL, "2")
    assert bot["enviados"][-1] == (
        "Listo, anoté un ingreso de $900.000 en Galicia · Pesos (Sueldo)."
    )
    despues = _ingresos(db)
    assert len(despues) == antes + 1
    assert despues[-1].categoria_id == cat_sue
    assert despues[-1].subcategoria_id == sub_sue

    db.expire_all()
    filas_alq = [
        r for r in db.scalars(select(RespuestaCobro)) if str(sub_alq) in (r.clave or "")
    ]
    assert len(filas_alq) == 1 and filas_alq[0].respuesta is None
    _bien_escritos(bot)


def test_a_con_concepto_o_un_solo_cobro_sin_lista(db, bot, monkeypatch):
    _pie_dos(db, bot, monkeypatch, dia_sueldo=5)
    _enviar(TEL, "300 mil de alquiler")
    assert bot["enviados"][-1] == (
        "Listo, anoté un ingreso de $300.000 en Galicia · Pesos (Alquileres)."
    )
    assert _respondida(db) == ["si"]
    _bien_escritos(bot)


def test_a_un_solo_cobro_pendiente_sin_lista(db, bot, monkeypatch):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "900 mil")
    assert bot["enviados"][-1] == (
        "Listo, anoté un ingreso de $900.000 en Galicia · Pesos (Sueldo)."
    )
    assert _respondida(db) == ["si"]
    _bien_escritos(bot)


# ---------------------------------------------------------------- B. "cuando cobro el sueldo"


def test_b_cuando_cobro_el_sueldo_aprendido_atrasado(db, bot, monkeypatch):
    _dos_cobros_aprendidos(db, bot, monkeypatch, dia_sueldo=5)
    _enviar(TEL, "cuando cobro el sueldo")
    assert bot["enviados"][-1] == (
        "Tu cobro del 5/12 todavía no entró.\n"
        "Cuando cobres, contame, así: _cobré 850 mil ayer_."
    )
    _bien_escritos(bot)


def test_b_cuando_cobro_el_sueldo_aprendido_futuro(db, bot, monkeypatch):
    _dos_cobros_aprendidos(db, bot, monkeypatch, dia_sueldo=10)
    _enviar(TEL, "cuando cobro el sueldo")
    assert bot["enviados"][-1] == "Tu próximo cobro es el 10/12, en 2 días."
    _bien_escritos(bot)


# ---------------------------------------------------------------- C. cambiar el cobro que arranca


@pytest.mark.parametrize(
    "dicho,frase,forma_nueva",
    [
        ("cobro por día", "por día o por trabajo", "dia_o_trabajo"),
        ("cobro los viernes", "todos los viernes", "semana"),
        ("cobro sin fecha fija", "sin fecha fija", "sin_fecha"),
    ],
)
@pytest.mark.parametrize("respuesta", ["sí", "no"])
def test_c_cambiar_cobro_que_arranca_por_uno_que_no_puede(
    db, bot, monkeypatch, dicho, frase, forma_nueva, respuesta
):
    u = bot["usuario"]
    u.ciclo_tipo, u.ciclo_valor, u.ciclo_ajuste_direccion = CicloTipo.DIA_FIJO, "15", None
    db.commit()
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _guardar_cobros(
        db, u, dict(nombre="Sueldo", forma="mes", regla="5"), mes="cuando_cobro"
    )
    antes = _mes(db, u)
    assert antes == ("cobro", CicloTipo.DIA_FIJO, "5")  # al elegirlo quedó el día del cobro

    _enviar(TEL, dicho)
    esperado = (
        "Ahora tengo Sueldo: el 5 de cada mes.\n"
        "Con eso tu mes va a arrancar siempre el 1 de cada mes.\n"
        f"¿Cobrás {frase}?"
    )
    assert bot["enviados"][-1] == esperado
    assert armar_interactivo(esperado) is not None
    assert _mes(db, u)[0] == "cobro"

    _enviar(TEL, respuesta)
    if respuesta == "sí":
        assert bot["enviados"][-1] == f"Listo, guardé que cobrás {frase}."
        assert _mes(db, u) == ("fijo", CicloTipo.DIA_FIJO, "1")
        cobros = cobros_persona_service.obtener_cobros(db, u, hoy=HOY).cobros
        assert len(cobros) == 1
        assert cobros[0].forma == forma_nueva
        assert not cobros[0].arranca_mes
    else:
        assert bot["enviados"][-1] == "Listo, lo dejo como estaba."
        assert _mes(db, u) == antes
        cobros = cobros_persona_service.obtener_cobros(db, u, hoy=HOY).cobros
        assert cobros[0].forma == "mes" and cobros[0].regla == "5"
        assert cobros[0].arranca_mes
    _bien_escritos(bot)


def test_c_con_dos_cobros_por_lista_pide_el_si(db, bot, monkeypatch):
    u = bot["usuario"]
    u.ciclo_tipo, u.ciclo_valor, u.ciclo_ajuste_direccion = CicloTipo.DIA_FIJO, "15", None
    db.commit()
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _guardar_cobros(
        db,
        u,
        dict(nombre="Sueldo", forma="mes", regla="5", arranca_mes=True),
        dict(nombre="Alquiler", forma="mes", regla="10"),
        mes="cuando_cobro",
    )

    _enviar(TEL, "cobro los viernes")
    assert bot["enviados"][-1] == (
        "¿Cuál cobrás todos los viernes?\n1. Sueldo\n2. Alquiler\n3. Es otro cobro"
    )

    _enviar(TEL, "1")
    assert bot["enviados"][-1] == (
        "Ahora tengo Sueldo: el 5 de cada mes.\n"
        "Con eso tu mes va a arrancar siempre el 1 de cada mes.\n"
        "¿Cobrás todos los viernes?"
    )
    assert _mes(db, u)[0] == "cobro"

    _enviar(TEL, "sí")
    assert bot["enviados"][-1] == "Listo, guardé que cobrás todos los viernes."
    assert _mes(db, u) == ("fijo", CicloTipo.DIA_FIJO, "1")
    cobros = cobros_persona_service.obtener_cobros(db, u, hoy=HOY).cobros
    sueldo = next(c for c in cobros if c.nombre == "Sueldo")
    assert sueldo.forma == "semana" and sueldo.dia_semana == 4 and not sueldo.arranca_mes
    _bien_escritos(bot)


def test_c_servicio_patch_con_arranca_mes_false_y_mes_dia(db, bot, monkeypatch):
    u = bot["usuario"]
    u.ciclo_tipo, u.ciclo_valor, u.ciclo_ajuste_direccion = CicloTipo.DIA_FIJO, "15", None
    db.commit()
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    _guardar_cobros(
        db, u, dict(nombre="Sueldo", forma="mes", regla="5"), mes="cuando_cobro"
    )
    cobro_id = cobros_persona_service.obtener_cobros(db, u, hoy=HOY).cobros[0].id

    resp = cobros_persona_service.editar_cobro(
        db,
        u,
        cobro_id,
        CobroPatchRequest(forma="dia_o_trabajo", arranca_mes=False, mes_dia=1),
        hoy=HOY,
    )
    assert resp.mes_modo == "fijo"
    assert resp.cobros[0].forma == "dia_o_trabajo"
    assert not resp.cobros[0].arranca_mes
    assert _mes(db, u) == ("fijo", CicloTipo.DIA_FIJO, "1")

    # Sin pasar de arranca_mes=True a False, mes_dia no toca el día del mes
    cobros_persona_service.editar_cobro(
        db, u, cobro_id, CobroPatchRequest(forma="sin_fecha", mes_dia=10), hoy=HOY
    )
    assert _mes(db, u) == ("fijo", CicloTipo.DIA_FIJO, "1")


# ---------------------------------------------------------------- D. "900" después del aviso


@pytest.mark.parametrize(
    "dicho,esperado",
    [
        ("900", Decimal("900")),
        ("si 900", Decimal("900")),
        ("fueron 900", Decimal("900")),
        ("900 de sueldo", Decimal("900")),
        ("casi 900", Decimal("900")),
        ("1200", Decimal("1200")),
        ("5000", Decimal("5000")),
        ("1.200", Decimal("1200")),
    ],
)
def test_d_leer_monto_dudoso_si(dicho, esperado):
    res = leer_monto_dudoso(dicho, HOY)
    assert res is not None and res[0] == esperado


@pytest.mark.parametrize(
    "dicho", ["900 mil", "$900", "900 dólares", "12000", "10", "el 10"]
)
def test_d_leer_monto_dudoso_no(dicho):
    assert leer_monto_dudoso(dicho, HOY) is None


_DUDOSOS = [
    ("900", "$900", 900),
    ("si 900", "$900", 900),
    ("fueron 900", "$900", 900),
    ("casi 900", "$900", 900),
    ("900 de sueldo", "$900", 900),
    ("1200", "$1.200", 1200),
    ("5000", "$5.000", 5000),
]


@pytest.mark.parametrize("dicho,m_fmt,valor", _DUDOSOS)
@pytest.mark.parametrize("cierre", ["sí", "900 mil", "no"])
def test_d_confirmar_monto_despues_del_aviso(db, bot, monkeypatch, dicho, m_fmt, valor, cierre):
    _pie(db, bot, monkeypatch)
    antes = _montos(db, TipoTransaccion.INGRESO)

    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == f"¿Anoto que cobraste {m_fmt}?"
    assert armar_interactivo(bot["enviados"][-1]) is not None
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    assert _respondida(db) == []

    _enviar(TEL, cierre)
    if cierre == "sí":
        assert bot["enviados"][-1] == (
            f"Listo, anoté un ingreso de {m_fmt} en Galicia · Pesos (Sueldo)."
        )
        assert valor in _montos(db, TipoTransaccion.INGRESO)
        assert _respondida(db) == ["si"]
    elif cierre == "900 mil":
        assert bot["enviados"][-1] == (
            "Listo, anoté un ingreso de $900.000 en Galicia · Pesos (Sueldo)."
        )
        assert 900000 in _montos(db, TipoTransaccion.INGRESO)
        assert _respondida(db) == ["si"]
    else:
        assert bot["enviados"][-1] == "Listo, no lo anoto."
        assert _montos(db, TipoTransaccion.INGRESO) == antes
        assert _respondida(db) == []
    _bien_escritos(bot)


@pytest.mark.parametrize("dicho", ["no, 900 mil", "eran 900 mil"])
def test_d_corregir_con_no_o_eran_no_cancela(db, bot, monkeypatch, dicho):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "900")
    assert bot["enviados"][-1] == "¿Anoto que cobraste $900?"
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == (
        "Listo, anoté un ingreso de $900.000 en Galicia · Pesos (Sueldo)."
    )
    assert _respondida(db) == ["si"]
    _bien_escritos(bot)


@pytest.mark.parametrize(
    "dicho,m_fmt",
    [("$900", "$900"), ("900 mil", "$900.000"), ("850000", "$850.000")],
)
def test_d_no_dudosos_sin_confirmar(db, bot, monkeypatch, dicho, m_fmt):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == (
        f"Listo, anoté un ingreso de {m_fmt} en Galicia · Pesos (Sueldo)."
    )
    assert _respondida(db) == ["si"]
    _bien_escritos(bot)


@pytest.mark.parametrize("cierre", ["sí", "900 mil", "no"])
def test_d_paso_monto_tambien_confirma_y_no_dudosos_no(db, bot, monkeypatch, cierre):
    _pie(db, bot, monkeypatch)
    antes = _montos(db, TipoTransaccion.INGRESO)

    _enviar(TEL, "sí")
    assert bot["enviados"][-1] == CUANTO
    _enviar(TEL, "900")
    assert bot["enviados"][-1] == "¿Anoto que cobraste $900?"
    assert _montos(db, TipoTransaccion.INGRESO) == antes

    _enviar(TEL, cierre)
    if cierre == "sí":
        assert bot["enviados"][-1] == (
            "Listo, anoté un ingreso de $900 en Galicia · Pesos (Sueldo)."
        )
        assert 900 in _montos(db, TipoTransaccion.INGRESO)
    elif cierre == "900 mil":
        assert bot["enviados"][-1] == (
            "Listo, anoté un ingreso de $900.000 en Galicia · Pesos (Sueldo)."
        )
        assert 900000 in _montos(db, TipoTransaccion.INGRESO)
    else:
        assert bot["enviados"][-1] == "Listo, no lo anoto."
        assert _montos(db, TipoTransaccion.INGRESO) == antes
    _bien_escritos(bot)


@pytest.mark.parametrize(
    "dicho,m_fmt",
    [("$900", "$900"), ("900 mil", "$900.000"), ("850000", "$850.000")],
)
def test_d_paso_monto_no_dudosos_sin_confirmar(db, bot, monkeypatch, dicho, m_fmt):
    _pie(db, bot, monkeypatch)
    _enviar(TEL, "sí")
    assert bot["enviados"][-1] == CUANTO
    _enviar(TEL, dicho)
    assert bot["enviados"][-1] == (
        f"Listo, anoté un ingreso de {m_fmt} en Galicia · Pesos (Sueldo)."
    )
    _bien_escritos(bot)


def test_d_otro_numero_pelado_vuelve_a_preguntar(db, bot, monkeypatch):
    _pie(db, bot, monkeypatch)
    antes = _montos(db, TipoTransaccion.INGRESO)
    _enviar(TEL, "900")
    _enviar(TEL, "no, 1200")
    assert bot["enviados"][-1] == "¿Anoto que cobraste $1.200?"
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    _enviar(TEL, "sí")
    assert bot["enviados"][-1] == "Listo, anoté un ingreso de $1.200 en Galicia · Pesos (Sueldo)."
    _bien_escritos(bot)


def test_d_paso_monto_sin_aviso_tambien_confirma(db, bot, monkeypatch):
    _dos_cobros_aprendidos(db, bot, monkeypatch, dia_sueldo=5)
    antes = _montos(db, TipoTransaccion.INGRESO)

    _enviar(TEL, "cobré")
    assert bot["enviados"][-1] == CUANTO
    _enviar(TEL, "900")
    assert bot["enviados"][-1] == "¿Anoto que cobraste $900?"
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    _enviar(TEL, "no")
    assert bot["enviados"][-1] == "Listo, no lo anoto."
    assert _montos(db, TipoTransaccion.INGRESO) == antes
    _bien_escritos(bot)


def test_d_confirmar_monto_con_dos_cobros_pregunta_cual(db, bot, monkeypatch):
    (_, sub_alq), (cat_sue, sub_sue) = _pie_dos(db, bot, monkeypatch, dia_sueldo=5)
    _enviar(TEL, "900")
    assert bot["enviados"][-1] == "¿Anoto que cobraste $900?"
    _enviar(TEL, "sí")
    assert bot["enviados"][-1] == LISTA_CUAL
    _enviar(TEL, "2")
    assert bot["enviados"][-1] == (
        "Listo, anoté un ingreso de $900 en Galicia · Pesos (Sueldo)."
    )
    nuevo = _ingresos(db)[-1]
    assert nuevo.monto == Decimal("900")
    assert nuevo.categoria_id == cat_sue
    assert nuevo.subcategoria_id == sub_sue
    db.expire_all()
    filas_alq = [
        r for r in db.scalars(select(RespuestaCobro)) if str(sub_alq) in (r.clave or "")
    ]
    assert len(filas_alq) == 1 and filas_alq[0].respuesta is None
    _bien_escritos(bot)


def test_d_cobro_en_dolares_cuatro_cifras_directo_y_tres_confirma(db, bot, monkeypatch):
    u = bot["usuario"]
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    for mes in range(6, 12):
        _alta_sueldo(db, u, bot["dolares"], date(2026, mes, 5), Decimal("1200"))
    fijar_hoy(monkeypatch, HOY)

    _ia(monkeypatch, deepcopy(GASTO))
    _enviar(TEL, "gasté 5000 en el kiosco con Santander")
    assert "¿Ya cobraste?" in bot["enviados"][-1]
    _ia(monkeypatch, NADA)

    # 3 cifras en dólares sí pide confirmación
    _enviar(TEL, "900")
    assert bot["enviados"][-1] == "¿Anoto que cobraste US$900?"
    _enviar(TEL, "no")
    assert bot["enviados"][-1] == "Listo, no lo anoto."

    # Volver a disparar el aviso para probar 4 cifras en dólares directo
    db.query(RespuestaCobro).delete()
    db.commit()
    gasto2 = deepcopy(GASTO)
    gasto2["entidades"]["monto"] = 4000
    gasto2["entidades"]["descripcion"] = "Café"
    _ia(monkeypatch, gasto2)
    _enviar(TEL, "gasté 4000 en el kiosco con Santander")
    assert "¿Ya cobraste?" in bot["enviados"][-1]
    _ia(monkeypatch, NADA)

    _enviar(TEL, "1200")
    assert bot["enviados"][-1] == (
        "Listo, anoté un ingreso de US$1.200 en Galicia · Dólares (Sueldo)."
    )
    _bien_escritos(bot)
