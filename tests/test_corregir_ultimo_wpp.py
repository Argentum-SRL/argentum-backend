# -*- coding: utf-8 -*-
"""
Corregir lo último anotado por WhatsApp (8.19, 28/12/2026): una fecha nunca se lee como monto, vale
la fecha que no se niega, un mensaje que habla de otra cosa no cambia lo anterior, y una compra con
tarjeta se corrige entera (o se dice que no antes de preguntar).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import Transaccion
from app.routers.whatsapp import correccion_compra_wpp as ccw
from tests.test_fallas_bot_m2d import _entorno_seguro, _resp_tx, db_fixture  # noqa: F401
from tests.test_fecha_sin_anio_wpp import _bot

HOY = date(2026, 12, 28)
KIOSCO = "Alimentación > Kiosco"
AYER, SABADO = "¿Lo cambio de hoy a ayer?", "¿Lo cambio de hoy a 26/12?"


def _ia(monto=5000, fecha="2026-12-28", **kw) -> dict:
    resp = _resp_tx(monto, KIOSCO, **kw)
    resp["entidades"]["fecha"] = fecha
    return resp


@pytest.fixture(name="decir")
def decir_fixture(db, monkeypatch):
    hablar = _bot(db, monkeypatch, HOY)

    def _decir(texto, ia=None):
        resp = hablar(texto, ia)
        assert problemas_texto_wpp(resp) == [], resp
        return resp

    return _decir


@pytest.mark.parametrize(
    "frase,propuesta",
    [
        ("era 26/12", SABADO),
        ("era 26 de diciembre", SABADO),
        ("fue 27/12", AYER),
        ("no, 26/12", SABADO),
        ("no, era 26/12", SABADO),
        ("la fecha era 26/12", SABADO),
        ("me equivoqué de fecha, era el 26-12", SABADO),
        ("no era el 28/12, era el 27/12", AYER),
        ("no era 28/12 era 26/12", SABADO),
        ("no era el 27/12 sino el 26/12", SABADO),
        ("no era el 28 de diciembre, era el 26 de diciembre", SABADO),
        ("era el 27/12, no el 28/12", AYER),
        ("eso era del 26/12 no de hoy", SABADO),
        ("no fue hoy, fue ayer", AYER),
        ("fue ayer no hoy", AYER),
        ("no fue el 26/12, fue ayer", AYER),
        ("fue anteayer no ayer", SABADO),
        ("el gasto fue el 26/12", SABADO),
        ("no, el kiosco era del 26/12", SABADO),
        ("no, fue el 26/12 a la noche", SABADO),
        ("eran 3000 y fue el 26/12", "¿Lo dejo en $3.000 en Kiosco desde Galicia (26/12)?"),
        ("no, era 26/12 y eran 3000 pesos", "¿Lo dejo en $3.000 en Kiosco desde Galicia (26/12)?"),
        ("no, eran 3 lucas el 26/12", "¿Lo dejo en $3.000 en Kiosco desde Galicia (26/12)?"),
        ("no eran 5000, eran 4000 y fue el 26/12", "¿Lo dejo en $4.000 en Kiosco desde Galicia (26/12)?"),
        ("no, fue con santander el 26/12", "¿Lo dejo en $5.000 en Kiosco desde Santander (26/12)?"),
        ("era supermercado y fue el 26/12", "¿Lo dejo en $5.000 en Supermercado desde Galicia (26/12)?"),
        # Con palabras de más alrededor de la fecha
        ("no, el alfajor fue el 26/12", SABADO),
        ("no boludo, fue el 26/12", SABADO),
        ("no amigo, fue el 26/12", SABADO),
        ("perdón era el 26/12 eh", SABADO),
        ("perdoná, fue el 26/12", SABADO),
        ("perdón, me confundí, fue el 26/12", SABADO),
        ("uy no, fue el 26/12", SABADO),
        ("fue el 26/12 antes de navidad", SABADO),
        ("fue el 26/12 a la salida del laburo", SABADO),
        ("fue el 26/12 pero me olvidé de anotarlo", SABADO),
        ("no, el del chino fue el 26/12", SABADO),
        ("en realidad fue el 26/12 a la salida", SABADO),
        ("no, fue ayer a la noche en lo de juan", AYER),
        ("fue ayer con los pibes", AYER),
        ("era de ayer, me colgué", AYER),
        ("sí pero fue ayer", AYER),
        ("dale, pero la compra fue ayer", AYER),
        ("ok, pero fue el 26/12", SABADO),
        ("epa, fue el 26/12", SABADO),
        ("igual fue ayer", AYER),
        ("ah, obvio, pero fue ayer", AYER),
        # Los montos de siempre
        ("era 3000", "¿Lo cambio de $5.000 a $3.000?"),
        ("no, eran 28000", "¿Lo cambio de $5.000 a $28.000?"),
        ("no eran 5000, eran 3000", "¿Lo cambio de $5.000 a $3.000?"),
        ("eran 3.000 no 5.000", "¿Lo cambio de $5.000 a $3.000?"),
    ],
)
def test_que_se_corrige(db, decir, frase, propuesta):
    decir("gasté 5000 en el kiosco", _ia())
    assert decir(frase) == propuesta


@pytest.mark.parametrize(
    "frase",
    [
        "la luz era de 25000 y vence el 26/12",
        "la luz era 25000 y vence el 26/12",
        "la luz era de 25000 y vence hoy",
        "el resumen era el 26/12",
        "el gasto del súper era del 26/12",
        "el alquiler era el 26/12",
        "no, netflix es el 26/12",
        "no, la primera cuota es el 26/12",
        "no, el vencimiento era el 26/12",
        "la factura de gas era de 18000, vencía el 20/12",
        "no, la luz vence el 26/12",
        "la luz es el 26/12",
        "netflix es el 26/12",
        "no, el alquiler era el 26/12",
        "no, el cumple de juan era el 26/12",
        "el turno era el 26/12",
        "no, internet era el 26/12",
        "ok, la luz fue ayer",
        "sí, el sueldo fue ayer",
        "dale, el alquiler era el 26/12",
    ],
)
def test_lo_que_habla_de_otra_cosa_no_cambia_lo_anterior(db, decir, frase):
    decir("gasté 5000 en el kiosco", _ia())
    resp = decir(frase, _ia(25000))
    if resp.startswith("¿Anoto"):
        resp = decir("sí")
    assert resp == "Listo, anoté $25.000 en Kiosco desde Galicia."
    db.expire_all()
    montos = {int(t.monto): t.fecha for t in db.execute(select(Transaccion)).scalars()}
    assert montos == {5000: HOY, 25000: HOY}


# ---------------------------------------------------------------- compras con tarjeta o en cuotas
def _foto(db) -> list:
    """Todo lo que quedó de la compra: el padre, el grupo, las cuotas y sus movimientos."""
    db.expire_all()
    grupo = db.execute(select(GrupoCuotas)).scalars().one()
    padre = db.get(Transaccion, grupo.transaccion_padre_id)
    cuotas = db.execute(select(Cuota).order_by(Cuota.numero_cuota)).scalars().all()
    return [
        (padre.monto, padre.fecha, padre.tarjeta_id, padre.billetera_id, padre.categoria_id, padre.subcategoria_id),
        (grupo.monto_total, grupo.total_financiado, grupo.cantidad_cuotas),
        [(c.numero_cuota, c.fecha_vencimiento, c.monto_proyectado, c.pagada, c.transaccion.monto,
          c.transaccion.fecha, c.transaccion.billetera_id, c.transaccion.subcategoria_id) for c in cuotas],
    ]


def _borrar(db, decir) -> None:
    decir("borralo")
    assert decir("sí") == "Listo, lo borré."
    assert db.execute(select(GrupoCuotas)).scalars().all() == []


COMPRAS = [
    ("gasté 90000 con la visa santander", {"tarjeta": "visa santander"}, "con la Visa Santander •••• 5077"),
    ("gasté 90000 en 3 cuotas con la amex", {"tarjeta": "amex"}, "con la Amex Galicia •••• 2745"),
    ("gasté 90000 en 7 cuotas con la visa galicia", {"tarjeta": "visa galicia"}, "con la Visa Galicia •••• 1506"),
    ("gasté 90000 en 3 cuotas con mercado crédito desde galicia", {"billetera": "galicia"}, "desde Galicia"),
]


@pytest.mark.parametrize("mensaje,kw,con_que", COMPRAS)
@pytest.mark.parametrize(
    "corrige,monto,fecha,propuesta,queda",
    [
        ("no, fue el 20/12", 90000, "2026-12-20", "¿Lo cambio de hoy a 20/12?", "$90.000 en Kiosco {} (20/12)"),
        ("era 1/12", 90000, "2026-12-01", "¿Lo cambio de hoy a 1/12?", "$90.000 en Kiosco {} (1/12)"),
        ("no, fue el 5/11", 90000, "2026-11-05", "¿Lo cambio de hoy a 5/11?", "$90.000 en Kiosco {} (5/11)"),
        ("no, eran 80000", 80000, "2026-12-28", "¿Lo cambio de $90.000 a $80.000?", "$80.000 en Kiosco {}"),
        ("no, eran 80000 y fue el 20/12", 80000, "2026-12-20", "¿Lo dejo en $80.000 en Kiosco {} (20/12)?",
         "$80.000 en Kiosco {} (20/12)"),
    ],
)
def test_corregir_queda_igual_que_anotarla_bien(db, decir, mensaje, kw, con_que, corrige, monto, fecha, propuesta, queda):
    if fecha < "2026-11-28" and "mercado" in mensaje:
        decir(mensaje, _ia(90000, **kw))
        decir("sí")
        assert decir(corrige) == ccw.AVISO_CUOTA_PASADA
        return
    decir(mensaje.replace("90000", str(monto)), _ia(monto, fecha, **kw))
    assert decir("sí").startswith("Listo")
    bien = _foto(db)
    _borrar(db, decir)

    decir(mensaje, _ia(90000, **kw))
    decir("sí")
    assert decir(corrige) == propuesta.format(con_que)
    assert decir("sí") == f"Listo, quedó {queda.format(con_que)}."
    assert _foto(db) == bien


def test_categoria_fecha_y_monto_juntos_en_una_compra_con_tarjeta(db, decir):
    decir("gasté 90000 en 3 cuotas con la amex", _ia(90000, tarjeta="amex"))
    decir("sí")
    propuesta = decir("no, era supermercado y fue el 20/12")
    assert propuesta == "¿Lo dejo en $90.000 en Supermercado con la Amex Galicia •••• 2745 (20/12)?"
    assert decir("sí").startswith("Listo, quedó $90.000 en Supermercado con la Amex Galicia •••• 2745 (20/12).")
    padre, _, cuotas = _foto(db)
    assert padre[1] == date(2026, 12, 20) and {c[7] for c in cuotas} == {padre[5]}


def test_la_cuenta_de_una_compra_con_tarjeta_no_se_pregunta(db, decir):
    decir("gasté 90000 con la amex", _ia(90000, tarjeta="amex"))
    decir("sí")
    antes = _foto(db)
    assert decir("no, fue con efectivo") == ccw.AVISO_CUENTA
    decir("sí")
    assert _foto(db) == antes


def test_con_una_cuota_paga_se_avisa_antes_de_preguntar(db, decir):
    decir("gasté 90000 en 3 cuotas con la amex", _ia(90000, tarjeta="amex"))
    decir("sí")
    cuota = db.execute(select(Cuota).where(Cuota.numero_cuota == 1)).scalars().one()
    cuota.pagada = True
    db.commit()
    antes = _foto(db)
    assert decir("no, fue el 20/12") == ccw.AVISO_PAGAS
    assert decir("no, eran 80000") == ccw.AVISO_PAGAS
    assert _foto(db) == antes
    assert decir("no, era supermercado") == "¿Lo cambio de Kiosco a Supermercado?"


def test_si_se_paga_entre_la_pregunta_y_el_si(db, decir):
    decir("gasté 90000 con la amex", _ia(90000, tarjeta="amex"))
    decir("sí")
    decir("no, eran 80000")
    db.execute(select(Cuota)).scalars().one().pagada = True
    db.commit()
    assert decir("sí") == ccw.AVISO_PAGAS
    assert _foto(db)[0][0] == D("90000")


def test_por_la_ia_tambien_se_avisa_antes(db, decir):
    decir("gasté 90000 con la amex", _ia(90000, tarjeta="amex"))
    decir("sí")
    ia = {"intent": "corregir", "confianza": 0.95, "slot_filling": False, "respuesta_usuario": "",
          "entidades": {"fecha": "2026-12-20"}}
    assert decir("cambiale el día al 20 dic", ia) == "¿Lo cambio de hoy a 20/12?"
    decir("sí")
    assert _foto(db)[0][1] == date(2026, 12, 20)
    ia["entidades"] = {"billetera": "santander"}
    assert decir("ponela en la otra cuenta", ia) == ccw.AVISO_CUENTA


@pytest.mark.parametrize("cuotas", [1, 3])
@pytest.mark.parametrize("frase", ["no, eran 6 cuotas", "eran 6 cuotas", "no, en 6 cuotas", "eran 6 pagos",
                                   "eran seis cuotas", "perdón, eran 6 cuotas", "eran 6 cuotas de 15000",
                                   "no, 80000 en 6 cuotas"])
def test_las_cuotas_de_una_compra_anotada_no_son_el_monto(db, decir, frase, cuotas):
    decir(f"gasté 90000{' en 3 cuotas' if cuotas == 3 else ''} con la amex", _ia(90000, tarjeta="amex"))
    decir("sí")
    antes = _foto(db)
    assert decir(frase) == ccw.AVISO_CUOTAS
    assert _foto(db) == antes


@pytest.mark.parametrize("frase", ["no, eran 6 cuotas", "eran 6 cuotas"])
def test_las_cuotas_de_un_gasto_comun_no_son_el_monto(db, decir, frase):
    decir("gasté 5000 en el kiosco", _ia())
    assert decir(frase) == ccw.AVISO_CUOTAS
    assert [int(t.monto) for t in db.execute(select(Transaccion)).scalars()] == [5000]


def test_si_ya_estaba_en_esas_cuotas_corrige_lo_demas(db, decir):
    decir("gasté 90000 en 3 cuotas con la amex", _ia(90000, tarjeta="amex"))
    decir("sí")
    assert decir("eran 80000 en 3 cuotas") == "¿Lo cambio de $90.000 a $80.000?"
