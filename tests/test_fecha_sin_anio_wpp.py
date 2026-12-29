# -*- coding: utf-8 -*-
"""
Fechas dichas sin año por WhatsApp (W6, 28/12/2026): el 3 de enero, "28/12" es el diciembre
que terminó, igual en gastos, correcciones, varios movimientos juntos y pases entre cuentas.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.billetera import Billetera
from app.models.transaccion import Transaccion
from app.routers.whatsapp import parsers
from app.routers.whatsapp.transferencias_texto import extraer_fecha
from app.services import ai_service
from app.utils.fecha import TZ_ARGENTINA, fecha_dicha, fecha_sin_anio
from tests.reloj import fijar_hoy
from tests.test_fallas_bot_m2d import (  # noqa: F401  (fixtures)
    _crear_usuario_completo,
    _entorno_seguro,
    _enviar,
    _resp_tx,
    db_fixture,
)
from tests.wpp_familias_helpers import instalar_enviados

ENE_3 = date(2027, 1, 3)
DIC_28 = date(2026, 12, 28)
MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)
FUTURA = "Todavía no pasó esa fecha: queda como estaba."
VIEJA = "Solo anoto hasta 60 días para atrás. Cambialo en miargentum.com"


# ---------------------------------------------------------------- la regla
@pytest.mark.parametrize(
    "hoy,dia,mes,esperada",
    [
        (ENE_3, 28, 12, date(2026, 12, 28)),
        (ENE_3, 31, 12, date(2026, 12, 31)),
        (ENE_3, 15, 11, date(2026, 11, 15)),
        (ENE_3, 1, 1, date(2027, 1, 1)),
        (ENE_3, 3, 1, ENE_3),
        (ENE_3, 20, 1, date(2027, 1, 20)),      # falta poco: sigue siendo futura
        (ENE_3, 3, 2, date(2027, 2, 3)),        # justo 31 días
        (ENE_3, 4, 2, date(2026, 2, 4)),        # 32 días
        (date(2027, 1, 1), 31, 12, date(2026, 12, 31)),
        (date(2027, 2, 20), 28, 12, date(2026, 12, 28)),
        (DIC_28, 28, 12, DIC_28),
        (DIC_28, 1, 12, date(2026, 12, 1)),
        (DIC_28, 31, 12, date(2026, 12, 31)),
        (date(2028, 3, 5), 29, 2, date(2028, 2, 29)),
        (date(2027, 3, 5), 29, 2, None),
        (date(2028, 1, 3), 29, 2, None),
        (ENE_3, 31, 11, None),
        (ENE_3, 10, 13, None),
        (ENE_3, 0, 5, None),
    ],
)
def test_fecha_sin_anio(hoy, dia, mes, esperada):
    assert fecha_sin_anio(dia, mes, hoy) == esperada


def test_fecha_dicha_con_anio_no_se_toca():
    assert fecha_dicha(28, 12, "2027", ENE_3) == date(2027, 12, 28)
    assert fecha_dicha(28, 12, "26", ENE_3) == date(2026, 12, 28)
    assert fecha_dicha(31, 2, "2026", ENE_3) is None


def test_cualquier_dia_de_los_ultimos_60_se_entiende_todo_el_anio(monkeypatch):
    """Cada día de dos años (con un bisiesto), los 60 anteriores, con número y con letras."""
    hoy = date(2027, 1, 1)
    while hoy <= date(2028, 12, 31):
        monkeypatch.setattr(parsers, "hoy_argentina", lambda h=hoy: h)
        for atras in range(61):
            f = hoy - timedelta(days=atras)
            assert parsers._parsear_fecha_texto(f"{f.day}/{f.month}") == f
        f = hoy - timedelta(days=hoy.toordinal() % 61)
        con_letras = f"el {f.day} de {MESES[f.month - 1]}"
        assert parsers._parsear_fecha_texto(con_letras) == f
        assert extraer_fecha(con_letras, hoy)[0] == f
        assert parsers._resolver_y_validar_fecha(f"{f.day}/{f.month}") == (f, None)
        hoy += timedelta(days=1)


@pytest.mark.parametrize(
    "texto,esperada",
    [
        ("28/12", date(2026, 12, 28)),
        ("28-12", date(2026, 12, 28)),
        ("28.12", date(2026, 12, 28)),
        ("el 28/12", date(2026, 12, 28)),
        ("del 28/12", date(2026, 12, 28)),
        ("el 28 de diciembre", date(2026, 12, 28)),
        ("del 5 de Noviembre", date(2026, 11, 5)),
        ("2/1", date(2027, 1, 2)),
        ("28/12/2026", date(2026, 12, 28)),
        ("28/12/26", date(2026, 12, 28)),
        ("28/12/2027", date(2027, 12, 28)),
        ("28 de diciembre de 2025", date(2025, 12, 28)),
        ("28 de diciembre del 2025", date(2025, 12, 28)),
        ("2026-12-28", date(2026, 12, 28)),
        ("ayer", date(2027, 1, 2)),
        ("anteayer", date(2027, 1, 1)),
        ("31/11", None),
        ("santander", None),
        ("", None),
    ],
)
def test_parsear_fecha_texto_en_enero(monkeypatch, texto, esperada):
    fijar_hoy(monkeypatch, ENE_3)
    assert parsers._parsear_fecha_texto(texto) == esperada


# ---------------------------------------------------------------- fecha que devuelve la IA
@pytest.mark.parametrize(
    "hoy,mensaje,de_la_ia,esperada",
    [
        (ENE_3, "gasté 5000 en el súper el 28/12", "2027-12-28", "2026-12-28"),
        (ENE_3, "gasté 5000 en el súper el 28/12", "2026-12-28", "2026-12-28"),
        (ENE_3, "gasté 2027 pesos el 28 de diciembre", "2027-12-28", "2026-12-28"),
        (ENE_3, "gasté 5000 el 28/12/2027", "2027-12-28", "2027-12-28"),
        (ENE_3, "gasté 5000 el 28/12/27", "2027-12-28", "2027-12-28"),
        (ENE_3, "gasté 5000 el 28 de diciembre de 2027", "2027-12-28", "2027-12-28"),
        (ENE_3, "gasté 5000 el 28 de diciembre del 2027", "2027-12-28", "2027-12-28"),
        (ENE_3, "5000 de kiosco el 28 de diciembre 2027", "2027-12-28", "2027-12-28"),
        (ENE_3, "el 28/12 de este año pago 5000", "2027-12-28", "2027-12-28"),
        (ENE_3, "el 28 de diciembre 2027 pesos de kiosco", "2027-12-28", "2026-12-28"),
        (ENE_3, "este año arranqué mal, gasté 5000 el 28/12", "2027-12-28", "2026-12-28"),
        # De verdad futuras: no se tocan
        (ENE_3, "el 15/3 pago 5000 de luz", "2027-03-15", "2027-03-15"),
        (ENE_3, "el 20/1 pago 5000 de luz", "2027-01-20", "2027-01-20"),
        (DIC_28, "el 2/1 pago 5000 de luz", "2027-01-02", "2027-01-02"),
        (DIC_28, "gasté 5000 el 20/12", "2026-12-20", "2026-12-20"),
        (ENE_3, "gasté 5000", None, None),
        (ENE_3, "gasté 5000", "cualquier cosa", "cualquier cosa"),
    ],
)
def test_ajustar_anio_sin_decir(monkeypatch, hoy, mensaje, de_la_ia, esperada):
    fijar_hoy(monkeypatch, hoy)
    entidades = {"fecha": de_la_ia, "transacciones_adicionales": [{"fecha": de_la_ia}, None]}
    parsers.ajustar_anio_sin_decir(entidades, mensaje)
    assert entidades["fecha"] == esperada
    assert entidades["transacciones_adicionales"][0]["fecha"] == esperada


# ---------------------------------------------------------------- conversación entera
def _bot(db, monkeypatch, hoy: date, cuentas_desde: datetime | None = None):
    """Bot con el día fijo. Las cuentas son de 90 días antes, no del día en que corre la prueba."""
    fijar_hoy(monkeypatch, hoy)
    usuario = _crear_usuario_completo(db)["usuario"]
    desde = cuentas_desde or datetime.combine(hoy - timedelta(days=90), time(12), TZ_ARGENTINA)
    for cuenta in db.execute(select(Billetera)).scalars():
        cuenta.fecha_creacion = desde.astimezone(timezone.utc)  # como la guarda la app
    db.commit()
    enviados = instalar_enviados(monkeypatch)

    def decir(texto: str, ia: dict | None = None) -> str:
        monkeypatch.setattr(ai_service, "procesar_mensaje", lambda *_a, **_kw: ia or {
            "intent": "desconocido", "confianza": 0.9, "slot_filling": False, "entidades": {},
        })
        _enviar(usuario.telefono, texto)
        return enviados[-1]

    return decir


def _ia(fecha: str | None = None, **kw) -> dict:
    resp = _resp_tx(5000, "Alimentación > Kiosco", **kw)
    resp["entidades"]["fecha"] = fecha
    return resp


def _unico(db) -> Transaccion:
    db.expire_all()
    return db.execute(select(Transaccion)).scalars().one()


@pytest.mark.parametrize(
    "frase",
    [
        "no, fue el 28/12",
        "fue el 28/12",
        "fue el 28 de diciembre",
        "no, el 28/12",
        "ese gasto es del 28/12",
        "me equivoqué, fue el 28-12",
        "en realidad era del 28 de diciembre",
        "no, fue el 28/12/2026",
        "no, fue el 28/12/26",
    ],
)
def test_corregir_en_enero_un_gasto_de_diciembre(db, monkeypatch, frase):
    decir = _bot(db, monkeypatch, ENE_3)
    decir("gasté 5000 en el kiosco ayer", _ia("2027-01-02"))
    assert decir(frase) == "¿Lo cambio de ayer a 28/12?"
    assert decir("sí").startswith("Listo, quedó $5.000 en Kiosco")
    tx = _unico(db)
    assert (tx.fecha, tx.monto) == (date(2026, 12, 28), Decimal("5000"))


@pytest.mark.parametrize(
    "frase,aviso",
    [
        ("no, fue el 28/12/2027", FUTURA),
        ("no, fue el 20/1", FUTURA),
        ("no, fue el 15/9", VIEJA),
        ("ese gasto es del 1 de octubre", VIEJA),
        ("fue el 15/9", VIEJA),
        ("no, fue 15/9", VIEJA),
        ("me equivoqué, fue el 15 de septiembre", VIEJA),
        ("en realidad fue el 15/9 del año pasado", VIEJA),
        ("no, eran 3000 y fue el 15/9", VIEJA),
        ("no, eran 3 lucas y fue el 15/9", VIEJA),
        ("no, fue el 15/9 y eran 3000 pesos", VIEJA),
        ("no, fue con Santander el 15/9", VIEJA),
        ("no, fue el 15/9 con Santander", VIEJA),
    ],
)
def test_corregir_con_fecha_que_no_se_puede_usar_avisa_y_no_cambia(db, monkeypatch, frase, aviso):
    decir = _bot(db, monkeypatch, ENE_3)
    decir("gasté 5000 en el kiosco ayer", _ia("2027-01-02"))
    assert decir(frase) == aviso
    decir("sí")
    tx = _unico(db)
    assert (tx.fecha, tx.monto) == (date(2027, 1, 2), Decimal("5000"))


NO_ES_CORRECCION = [
    (DIC_28, "la luz era de 25000 y vence el 10/1"),
    (DIC_28, "el alquiler era de 350.000, vence el 10 de enero"),
    (DIC_28, "no, la cuota del auto era de 90.000 y vence el 5/1"),
    (DIC_28, "el cumple de mamá era el 10/1, 20000 de regalo"),
    (DIC_28, "¿cuánto era el saldo el 15/9?"),
    (DIC_28, "cuánto era el gasto del 15/9"),
    (DIC_28, "cuánto era el gasto del 20/12"),
    (DIC_28, "el resumen era el 10/1"),
    (DIC_28, "no, netflix es el 15 de enero"),
    (ENE_3, "la luz era de 25000 y vence el 15/1"),
    (ENE_3, "cuánto era el gasto del 28/12"),
    (ENE_3, "¿cuánto era el saldo el 28/12?"),
    (ENE_3, "no, la primera cuota es el 10/2"),
    (ENE_3, "no sé si el cumple es el 15/3"),
    (ENE_3, "no, el alquiler vence el 15/3"),
    (ENE_3, "es el 15/3"),
    (ENE_3, "era el 15/9?"),
    (ENE_3, "no era con galicia el gasto de 5000 del 15/9"),
]


@pytest.mark.parametrize("anterior", ["hoy", "ayer"])
@pytest.mark.parametrize("hoy,frase", NO_ES_CORRECCION)
def test_lo_que_no_es_correccion_llega_a_la_ia_y_se_anota(db, monkeypatch, hoy, frase, anterior):
    """Con el gasto anterior de hoy o de ayer, el mensaje no se pierde con el aviso de fecha."""
    decir = _bot(db, monkeypatch, hoy)
    antes = hoy - timedelta(days=anterior == "ayer")
    decir("gasté 5000 en el kiosco", _ia(antes.isoformat()))
    ia = _ia()
    ia["entidades"]["monto"] = 25000
    resp = decir(frase, ia)
    # Directo o con propuesta, según cuánto se parece el mensaje a un gasto
    if resp == "¿Anoto $25.000 en Kiosco desde Galicia?":
        resp = decir("sí")
    assert resp == "Listo, anoté $25.000 en Kiosco desde Galicia."
    montos = {int(t.monto): t.fecha for t in db.execute(select(Transaccion)).scalars()}
    assert montos == {5000: antes, 25000: hoy}


def test_corregir_por_la_ia_con_fecha_que_no_se_puede_usar(db, monkeypatch):
    """La frase no la entiende el detector y la fecha la saca la IA."""
    decir = _bot(db, monkeypatch, ENE_3)
    decir("gasté 5000 en el kiosco ayer", _ia("2027-01-02"))
    ia = {"intent": "corregir", "confianza": 0.95, "slot_filling": False,
          "entidades": {"fecha": "2026-09-15"}, "respuesta_usuario": ""}
    assert decir("cambiale el día al 15 sept", ia) == VIEJA
    ia["entidades"] = {"fecha": "2027-12-28"}
    assert decir("cambiale el día al 28 dic", ia) == "¿Lo cambio de ayer a 28/12?"


@pytest.mark.parametrize("frase,monto", [("no, eran 12.12", "12.12"), ("no, 10.12", "10.12")])
def test_un_monto_con_centavos_no_es_una_fecha(db, monkeypatch, frase, monto):
    decir = _bot(db, monkeypatch, ENE_3)
    decir("gasté 5000 en el kiosco", _ia())
    decir(frase)
    decir("sí")
    tx = _unico(db)
    assert (tx.fecha, tx.monto) == (ENE_3, Decimal(monto))


def test_corregir_la_propuesta_antes_de_anotar(db, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "UMBRAL_CONFIANZA_IA", 0.85)
    decir = _bot(db, monkeypatch, ENE_3)
    decir("gasté 5000 en el kiosco", _ia(confianza=0.70))
    assert decir("fue el 28/12") == "¿Anoto $5.000 en Kiosco desde Galicia (28/12)?"
    decir("sí")
    assert _unico(db).fecha == date(2026, 12, 28)


@pytest.mark.parametrize("de_la_ia", ["2027-12-28", "2026-12-28"])
def test_gasto_nuevo_de_diciembre(db, monkeypatch, de_la_ia):
    decir = _bot(db, monkeypatch, ENE_3)
    resp = decir("gasté 5000 en el kiosco el 28/12", _ia(de_la_ia))
    assert resp == "Listo, anoté $5.000 en Kiosco desde Galicia (28/12)."
    assert _unico(db).fecha == date(2026, 12, 28)


@pytest.mark.parametrize(
    "creada,gasto,avisa",
    [
        (datetime(2026, 12, 28, 23, 30, tzinfo=TZ_ARGENTINA), DIC_28, False),  # en UTC ya es 29
        (datetime(2026, 12, 29, 9, 0, tzinfo=TZ_ARGENTINA), DIC_28, True),
        (datetime(2026, 12, 31, 23, 30, tzinfo=TZ_ARGENTINA), date(2026, 12, 31), False),
        (datetime(2027, 1, 1, 0, 30, tzinfo=TZ_ARGENTINA), date(2026, 12, 31), True),
    ],
)
def test_aviso_de_saldo_solo_si_es_de_antes_de_cargar_la_cuenta(
    db, monkeypatch, creada, gasto, avisa
):
    decir = _bot(db, monkeypatch, ENE_3, cuentas_desde=creada)
    resp = decir(f"gasté 5000 en el kiosco el {gasto:%d/%m}", _ia(gasto.isoformat()))
    esperada = f"Listo, anoté $5.000 en Kiosco desde Galicia ({gasto:%d/%m})."
    if avisa:
        esperada += (
            f"\nOjo: es de antes del {creada:%d/%m}: cuenta en el mes, pero no cambia tu saldo."
        )
    assert resp == esperada


def test_varios_gastos_juntos_de_los_dos_anios(db, monkeypatch):
    decir = _bot(db, monkeypatch, ENE_3)
    ia = _ia("2027-12-28")
    ia["entidades"]["transacciones_adicionales"] = [
        {"monto": 7000, "moneda": "ARS", "tipo": "egreso", "categoria": "Alimentación > Verdulería",
         "descripcion": "verdulería", "fecha": None},
        {"monto": 9000, "moneda": "ARS", "tipo": "egreso", "categoria": "Alimentación > Supermercado",
         "descripcion": "súper", "fecha": "2027-01-02"},
    ]
    resp = decir("el 28/12 gasté 5000 en kiosco y 7000 en verdulería, ayer 9000 en el súper", ia)
    if resp.startswith("¿"):
        decir("sí")
    fechas = {int(t.monto): t.fecha for t in db.execute(select(Transaccion)).scalars()}
    assert fechas == {
        5000: date(2026, 12, 28), 7000: date(2026, 12, 28), 9000: date(2027, 1, 2),
    }


def test_un_gasto_de_verdad_futuro_se_sigue_avisando(db, monkeypatch):
    decir = _bot(db, monkeypatch, ENE_3)
    resp = decir("gasté 5000 en el kiosco el 15/3", _ia("2027-03-15"))
    assert "Todavía no pasó esa fecha: va con fecha de hoy." in resp
    assert _unico(db).fecha == ENE_3
