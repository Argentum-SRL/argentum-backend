# -*- coding: utf-8 -*-
"""
Compras con tarjeta por WhatsApp (W1, W2 y W3, 28/12/2026): el monto, la tarjeta y la fecha que
se anotan son los que dijo la persona, y si hay duda se pregunta o se avisa.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import Billetera
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import MetodoPago, Transaccion
from app.routers.whatsapp.parsers import _interpretar_cuotas
from tests.test_fallas_bot_m2d import _entorno_seguro, _resp_tx, db_fixture  # noqa: F401
from tests.test_fecha_sin_anio_wpp import _bot

HOY = date(2026, 12, 28)
SUPER, VERDU, KIOSCO = (f"Alimentación > {s}" for s in ("Supermercado", "Verdulería", "Kiosco"))
VISA_GAL, AMEX, VISA_SAN = "•••• 1506", "•••• 2745", "•••• 5077"
VIEJA = "Solo anoto hasta 60 días para atrás: va con fecha de hoy.\n"
FUTURA = "Todavía no pasó esa fecha: va con fecha de hoy.\n"
MENU_VISAS = "\n1. Visa Galicia •••• 1506\n2. Visa Santander •••• 5077"


# ---------------------------------------------------------------- W1: el monto
@pytest.mark.parametrize(
    "mensaje,de_la_ia,cuotas,total",
    [
        ("compré 2 remeras por 40000 en 3 cuotas", 40000, 3, 40000),
        ("compré 2 remeras por 40000 en 3 cuotas", None, 3, 40000),
        ("una tele de 55 pulgadas a 960000 en 12 cuotas", 960000, 12, 960000),
        ("compré el 10/9 de 600000 en 12 cuotas", 600000, 12, 600000),
        ("heladera 900000 el 5/12 en 12 cuotas", 900000, 12, 900000),
        ("iphone 15 a 1.500.000 en 18 cuotas", 1500000, 18, 1500000),
        ("iphone 15 a 1 palo y medio en 18 cuotas", 1500000, 18, 1500000),
        ("heladera 1.200.000 en 12 cuotas", 1200000, 12, 1200000),
        ("heladera 1.200.000 en 12 cuotas", None, 12, 1200000),
        ("heladera en 12 cuotas de 1.200.000", 1200000, 12, 14400000),
        ("un total de 1.200.000 en 6 cuotas", 1200000, 6, 1200000),
        ("heladera 900.000,50 en 2 cuotas", 900000.5, 2, 900000.5),
        ("3 cuotas sin interés de 12.500,50", 12500.5, 3, 37501.5),
        ("40000 en 2 remeras en 3 cuotas", 40000, 3, 40000),
        ("8 empanadas por 20000 en 2 pagos", 20000, 2, 20000),
        ("gasté 80 mil en zapatillas en 3 cuotas", 80000, 3, 80000),
        ("tele de 55 a 1,2 palos en 12 cuotas", 1200000, 12, 1200000),
        ("celu de 500 dólares en 3 cuotas", 500, 3, 500),
        ("tele a $960.000 en 12 cuotas", 960000, 12, 960000),
        ("tele $ 960.000 en 12 cuotas", 960000, 12, 960000),
        # El valor de cada cuota sigue siendo de cada cuota
        ("6 cuotas de 15000 cada una", 15000, 6, 90000),
        ("en 6 cuotas la tele, 15000 cada una", 15000, 6, 90000),
        ("6 cuotas, 15000 por mes", 15000, 6, 90000),
        ("compré 3 remeras en 6 cuotas de 15000 cada una", 15000, 6, 90000),
        ("compré el 10/9 en 3 cuotas de 20000", 20000, 3, 60000),
        ("zapatillas en 3 cuotas de 15000, total 45000", 45000, 3, 45000),
        ("en 2 pagos de 30 lucas", 30000, 2, 60000),
        # El precio de contado nunca es el de la compra en cuotas
        ("120000 en 6 cuotas, de contado 90000", 90000, 6, 120000),
        # Varias unidades
        ("compré 4 cubiertas a 100000 cada una en 6 cuotas", 400000, 6, 400000),
        ("compré 4 cubiertas a 100000 cada una en 6 cuotas", 100000, 6, 400000),
        ("compré 2 zapatillas a 90000 c/u en 3 cuotas", 90000, 3, 180000),
        ("compré en 3 cuotas 2 remeras a 20000 cada una", 20000, 3, 40000),
        # El día, la hora y las medidas no son cuántas compró
        ("el 10 compré zapatillas a 50000 cada una en 3 cuotas", 50000, 3, 50000),
        ("el 10/12 compré zapatillas a 50000 cada una en 3 cuotas", 50000, 3, 50000),
        ("el 10 de diciembre compré zapatillas a 50000 cada una en 3 cuotas", 50000, 3, 50000),
        ("a las 10 compré remeras a 20000 cada una en 3 cuotas", 20000, 3, 20000),
        ("hace 5 días compré remeras a 20000 cada una en 3 cuotas", 20000, 3, 20000),
        ("compré buzos a 30000 cada uno el 25 en 3 cuotas", 30000, 3, 30000),
        ("compré remeras talle 42 a 20000 cada una en 3 cuotas", 20000, 3, 20000),
        ("el 10 compré 2 remeras a 20000 cada una en 3 cuotas", 20000, 3, 40000),
        ("a las 10 y media compré 2 remeras a 20000 cada una en 3 cuotas", 20000, 3, 40000),
        ("compré 6 medias a 5000 cada una el 5/12 en 3 cuotas", 5000, 3, 30000),
        ("2 teles de 50 pulgadas a 300000 cada una en 6 cuotas", 300000, 6, 600000),
        ("compré 2 iphone 15 a 900000 cada uno en 3 cuotas", 900000, 3, 1800000),
        ("compré dos remeras a 20000 cada una en 3 cuotas", 20000, 3, 40000),
        ("2 entradas de 50000 en 3 cuotas", 100000, 3, 100000),
        ("2 entradas de 50000 en 3 cuotas", 50000, 3, 50000),
    ],
)
def test_monto_de_la_compra_en_cuotas(mensaje, de_la_ia, cuotas, total):
    ia = D(str(de_la_ia)) if de_la_ia is not None else None
    cant, cuota, tot, ambiguo, error = _interpretar_cuotas(mensaje, ia)
    assert (cant, tot, ambiguo, error) == (cuotas, D(str(total)), False, None)
    assert abs(cuota * cant - tot) < 1


def test_si_la_ia_entendio_otro_total_pregunta():
    """La persona dijo $50.000 cada una y la IA $150.000: no se anota ninguno por la duda."""
    msg = "el 10 compré zapatillas a 50000 cada una en 3 cuotas"
    assert _interpretar_cuotas(msg, D(150000))[3] is True
    assert _interpretar_cuotas("2 zapatillas en 3 cuotas a 50000 cada una", D(100000))[3] is True


def test_monto_en_muchas_formas_de_decirlo():
    """Cualquier monto, con cantidades, medidas y fechas antes: el total es siempre el monto."""
    formas = (
        "compré 2 remeras por {m} en {n} cuotas", "tele de 55 pulgadas a {m} en {n} cuotas",
        "el 10/9 gasté {m} en {n} cuotas", "{m} de zapatillas en {n} cuotas", "iphone 15 a ${m} en {n} pagos",
        "con la visa 1506 compré por {m} en {n} cuotas",
    )
    for monto in (5000, 12345, 40000, 99999, 150000, 1200000, 12345678):
        for escrito in (str(monto), f"{monto:,}".replace(",", ".")):
            for n in (2, 3, 12, 24):
                for forma in formas:
                    msg = forma.format(m=escrito, n=n)
                    assert _interpretar_cuotas(msg, D(monto))[::2][:2] == (n, D(monto)), msg


def test_cuotas_fuera_de_rango_y_sin_aclarar():
    assert _interpretar_cuotas("compré 2 remeras por 40000 en 60 cuotas", D(40000))[4] == (
        "Las cuotas tienen que ser entre 1 y 48."
    )
    assert _interpretar_cuotas("compré una tele de 90000 y son 3 cuotas", D(90000))[3] is True


# ---------------------------------------------------------------- conversaciones enteras
def _ia(*ops: tuple, **extra) -> dict:
    """(monto, categoría, tarjeta, billetera) de cada gasto, como los devuelve la IA."""
    ops = [(*op, None, None)[:4] for op in ops]
    monto, categoria, tarjeta, billetera = ops[0]
    resp = _resp_tx(monto, categoria, tarjeta=tarjeta, billetera=billetera)
    if len(ops) > 1:
        resp["entidades"]["transacciones_adicionales"] = [
            {"monto": m, "moneda": "ARS", "tipo": "egreso", "categoria": c, "descripcion": "x",
             "fecha": None, "tarjeta": t, "billetera": b} for m, c, t, b in ops[1:]
        ]
    resp["entidades"].update(extra)
    return resp


def _compras(db) -> list[tuple]:
    """(monto, tarjeta o cuenta, fecha) de lo anotado, sin las cuotas."""
    db.expire_all()
    res = []
    for t in db.execute(select(Transaccion).order_by(Transaccion.monto)).scalars():
        if t.es_cuota_hija:
            continue
        con_tarjeta = t.metodo_pago == MetodoPago.CREDITO
        quien = db.get(TarjetaCredito, t.tarjeta_id) if con_tarjeta else db.get(Billetera, t.billetera_id)
        res.append((int(t.monto), quien.nombre, t.fecha))
    return res


@pytest.fixture(name="decir")
def decir_fixture(db, monkeypatch):
    hablar = _bot(db, monkeypatch, HOY)

    def _decir(texto: str, ia: dict | None = None) -> str:
        resp = hablar(texto, ia)
        assert problemas_texto_wpp(resp) == [], resp
        return resp

    return _decir


def _dos(tarjeta_1=None, tarjeta_2=None, cuenta_1=None) -> dict:
    return _ia((5000, SUPER, tarjeta_1, cuenta_1), (7000, VERDU, tarjeta_2))


# ---------------------------------------------------------------- W2: la tarjeta, en listas
@pytest.mark.parametrize("respuesta,tarjeta", [("1", VISA_GAL), ("2", VISA_SAN), ("santander", VISA_SAN),
                                               ("la visa galicia", VISA_GAL), ("5077", VISA_SAN)])
def test_dos_gastos_con_una_visa_teniendo_dos(db, decir, respuesta, tarjeta):
    msg = "gasté 5000 en el súper y 7000 en verdulería con la visa"
    assert decir(msg, _dos("visa", "visa")) == "¿Con qué tarjeta fueron los gastos?" + MENU_VISAS
    assert _compras(db) == []
    assert decir(respuesta).startswith("¿Anoto estos 2 gastos?\n- $5.000 en Supermercado, en un pago · Visa")
    assert decir("sí").startswith("Listo, anoté 2 gastos:\n- $5.000 en Supermercado, en un pago · Visa")
    assert _compras(db) == [(5000, tarjeta, HOY), (7000, tarjeta, HOY)]


def test_dos_gastos_no_mueven_ninguna_cuenta(db, decir):
    antes = {b.nombre: b.saldo_actual for b in db.execute(select(Billetera)).scalars()}
    decir("gasté 5000 en el súper y 7000 en verdulería con la visa", _dos("visa", "visa"))
    decir("1")
    decir("sí")
    db.expire_all()
    assert {b.nombre: b.saldo_actual for b in db.execute(select(Billetera)).scalars()} == antes


@pytest.mark.parametrize("de_la_ia", [_dos(), _dos("tarjeta de crédito", "tarjeta de crédito")])
def test_con_tarjeta_de_credito_sin_decir_cual(db, decir, de_la_ia):
    resp = decir("con tarjeta de crédito gasté 5000 en el súper y 7000 en verdulería", de_la_ia)
    assert resp.startswith("¿Con qué tarjeta fueron los gastos?\n1. ") and "3. " in resp
    decir("amex")
    decir("sí")
    assert _compras(db) == [(5000, AMEX, HOY), (7000, AMEX, HOY)]


@pytest.mark.parametrize("texto", ["con tarjeta de crédito", "con la visa", "con la tarjeta"])
def test_con_una_sola_tarjeta_no_pregunta(db, decir, texto):
    for t in db.execute(select(TarjetaCredito)).scalars():
        if t.nombre != VISA_GAL:
            db.delete(t)
    db.commit()
    resp = decir(f"{texto} gasté 5000 en el súper y 7000 en verdulería", _dos())
    assert resp.startswith("¿Anoto estos 2 gastos?")
    decir("sí")
    assert _compras(db) == [(5000, VISA_GAL, HOY), (7000, VISA_GAL, HOY)]


def test_tarjeta_nombrada_entera(db, decir):
    assert decir(
        "con la visa santander gasté 5000 en el súper y 7000 en verdulería", _dos()
    ).startswith("¿Anoto estos 2 gastos?")
    decir("sí")
    assert _compras(db) == [(5000, VISA_SAN, HOY), (7000, VISA_SAN, HOY)]


@pytest.mark.parametrize(
    "mensaje,de_la_ia,primera",
    [
        ("5000 en el súper con efectivo y 7000 en verdulería con la visa", _dos(None, "visa", "efectivo"),
         "Efectivo Pesos"),
        ("5000 en el súper con débito y 7000 en verdulería con la visa", _dos(None, "visa"), "Galicia"),
        ("5000 en el súper con la amex y 7000 en verdulería con la visa", _dos("amex", "visa"), AMEX),
    ],
)
def test_cada_gasto_con_lo_suyo(db, decir, mensaje, de_la_ia, primera):
    assert decir(mensaje, de_la_ia) == "¿Con qué tarjeta fueron los $7.000 de Verdulería?" + MENU_VISAS
    decir("2")
    decir("sí")
    assert _compras(db) == [(5000, primera, HOY), (7000, VISA_SAN, HOY)]


def test_tres_gastos_dos_con_la_misma_duda(db, decir):
    ia = _ia((5000, SUPER, "amex"), (7000, VERDU, "visa"), (8000, KIOSCO, "visa"))
    decir("5000 súper con la amex, 7000 verdulería con la visa y 8000 kiosco con la visa", ia)
    assert decir("1").startswith("¿Anoto estos 3 gastos?")
    decir("sí")
    assert _compras(db) == [(5000, AMEX, HOY), (7000, VISA_GAL, HOY), (8000, VISA_GAL, HOY)]


@pytest.mark.parametrize("fin", ["con débito", "con visa débito", "con la tarjeta de débito", ""])
def test_sin_tarjeta_de_credito_sale_de_la_cuenta(db, decir, fin):
    ia = _dos("visa", "visa") if "visa" in fin else _dos()
    assert decir(f"gasté 5000 en el súper y 7000 en verdulería {fin}", ia).startswith("Listo, anoté 2 gastos")
    assert _compras(db) == [(5000, "Galicia", HOY), (7000, "Galicia", HOY)]


def test_tarjeta_que_la_ia_inventa_no_cuenta(db, decir):
    decir("gasté 5000 en el súper y 7000 en verdulería", _dos("visa galicia", "visa galicia"))
    assert _compras(db) == [(5000, "Galicia", HOY), (7000, "Galicia", HOY)]


def test_respuestas_que_no_sirven_y_no_anotar(db, decir):
    decir("gasté 5000 en el súper y 7000 en verdulería con la visa", _dos("visa", "visa"))
    assert decir("5") == "Ese número no está en la lista. Elegí del 1 al 2."
    assert decir("naranja") == "No encontré esa tarjeta. Elegí una:" + MENU_VISAS
    decir("1")
    assert decir("no") == "Listo, no lo anoto."
    assert _compras(db) == []


@pytest.mark.parametrize("respuesta,veces", [("los dos", 2), ("uno solo", 1)])
def test_dos_iguales_con_la_misma_tarjeta(db, decir, respuesta, veces):
    decir("5000 en el súper y 5000 en el súper con la visa", _ia((5000, SUPER, "visa"), (5000, SUPER, "visa")))
    assert decir("1") == "Mandaste 2 veces $5.000 en Supermercado. ¿Anoto los dos?"
    decir(respuesta)
    assert _compras(db) == [(5000, VISA_GAL, HOY)] * veces


def test_en_cuotas_dentro_de_la_lista(db, decir):
    ia = _dos("visa", "visa")
    ia["entidades"]["cantidad_cuotas"] = 3
    decir("5000 en el súper en 3 cuotas y 7000 en verdulería con la visa", ia)
    assert "- 3 cuotas de $1.666,67 en Supermercado · Visa Santander" in decir("2")
    decir("sí")
    hijas = db.execute(select(Transaccion).where(Transaccion.es_cuota_hija.is_(True))).scalars().all()
    assert len(hijas) == 3 + 1


def test_primero_la_tarjeta_y_despues_la_cuenta(db, decir):
    """Sin cuenta principal, el que no fue con tarjeta también se pregunta, en el mensaje siguiente."""
    for b in db.execute(select(Billetera)).scalars():
        b.es_principal = False
    db.commit()
    resp = decir("5000 en el súper y 7000 en verdulería con la visa", _dos(None, "visa"))
    assert resp.startswith("¿Con qué tarjeta fueron los $7.000 de Verdulería?")
    resp = decir("1")
    assert resp.startswith("¿De qué cuenta sali")
    resp = decir("efectivo")
    assert resp.startswith("¿Anoto estos 2 gastos?")
    decir("sí")
    assert _compras(db) == [(5000, "Efectivo Pesos", HOY), (7000, VISA_GAL, HOY)]


# ---------------------------------------------------------------- W3: la fecha
@pytest.mark.parametrize(
    "dias,aviso,muestra",
    [(0, "", ""), (1, "", ", ayer"), (18, "", ", 10/12"), (60, "", ", 29/10"),
     (61, VIEJA, ""), (109, VIEJA, ""), (-3, FUTURA, ""), (-77, FUTURA, "")],
)
@pytest.mark.parametrize("cuotas", [1, 12])
def test_la_propuesta_dice_la_fecha(db, decir, dias, aviso, muestra, cuotas):
    fecha = HOY - timedelta(days=dias)
    en_cuotas = f" en {cuotas} cuotas" if cuotas > 1 else ""
    resp = decir(
        f"compré zapatillas 90000{en_cuotas} con la visa santander",
        _ia((90000, SUPER, "visa santander"), fecha=fecha.isoformat()),
    )
    muestra_1 = f" ({muestra[2:]})" if muestra else ""
    esperado = (
        f"12 cuotas de $7.500 en Supermercado con la Visa Santander •••• 5077 ($90.000{muestra}).\n"
        if cuotas > 1 else f"$90.000 en Supermercado con la Visa Santander •••• 5077, en un pago{muestra_1}.\n"
    )
    assert resp.startswith(aviso + esperado)
    decir("sí")
    assert _compras(db) == [(90000, VISA_SAN, HOY if aviso else fecha)]


def test_la_fecha_no_se_pierde_en_las_preguntas(db, decir):
    ia = _ia((90000, SUPER, "visa"), fecha="2026-09-10")
    assert decir("compré zapatillas 90000 con la visa el 10/9 y son 3 cuotas", ia) == (
        "¿Los $90.000 son el total o cada cuota?"
    )
    assert decir("el total") == "¿Con qué tarjeta fue?" + MENU_VISAS
    assert decir("1").startswith(VIEJA + "3 cuotas de $30.000")


def test_cuotas_sin_tarjeta_tambien_avisa(db, decir):
    ia = _ia((90000, SUPER), fecha="2026-09-10")
    decir("compré zapatillas de 90000 en 3 cuotas con mercado crédito el 10/9", ia)
    assert decir("galicia").startswith(VIEJA + "3 cuotas de $30.000 en Supermercado desde Galicia ($90.000).\n")


def test_cuotas_sin_tarjeta_muestra_la_fecha(db, decir):
    ia = _ia((90000, SUPER), fecha="2026-12-10")
    decir("compré zapatillas de 90000 en 3 cuotas con mercado crédito el 10/12", ia)
    assert "desde Galicia ($90.000, 10/12).\n" in decir("galicia")
    assert "3 cuotas de $20.000 en Supermercado desde Galicia ($60.000, 10/12).\n" in decir("no, eran 60000")


# ---------------------------------------------------------------- la tarjeta, en una sola compra
def test_total_o_cuota_no_pierde_la_tarjeta(db, decir):
    decir("compré zapatillas 90000 con la visa santander y son 3 cuotas", _ia((90000, SUPER, "visa santander")))
    assert "con la Visa Santander •••• 5077 ($270.000)" in decir("cada cuota")
    decir("sí")
    assert _compras(db) == [(270000, VISA_SAN, HOY)]


@pytest.mark.parametrize(
    "corrige,queda",
    [
        ("no, fue con la visa santander", (90000, VISA_SAN, HOY)),
        ("con la 5077", (90000, VISA_SAN, HOY)),
        ("no, fue con efectivo", (90000, "Efectivo Pesos", HOY)),
        ("no, fue con galicia", (90000, "Galicia", HOY)),
        ("no, eran 80000", (80000, AMEX, HOY)),
        ("no, eran 80000 con la visa santander", (80000, VISA_SAN, HOY)),
        ("no eran 90000, eran 60000 con la visa santander", (60000, VISA_SAN, HOY)),
        ("no, fue el 20/12", (90000, AMEX, date(2026, 12, 20))),
        ("no, fue el 20/12 con la visa santander", (90000, VISA_SAN, date(2026, 12, 20))),
        ("fue ayer con la visa santander", (90000, VISA_SAN, date(2026, 12, 27))),
    ],
)
@pytest.mark.parametrize("cuotas", [1, 3])
def test_corregir_la_propuesta(db, decir, corrige, queda, cuotas):
    en_cuotas = f" en {cuotas} cuotas" if cuotas > 1 else ""
    decir(f"compré zapatillas 90000{en_cuotas} con la amex", _ia((90000, SUPER, "amex")))
    resp = decir(corrige)
    assert f"${queda[0]:,}".replace(",", ".") in resp
    decir("sí")
    assert _compras(db) == [queda]
    hijas = db.execute(select(Transaccion).where(Transaccion.es_cuota_hija.is_(True))).scalars().all()
    assert len(hijas) == (cuotas if queda[1].startswith("••••") else 0)


def test_corregir_con_una_tarjeta_que_puede_ser_mas_de_una(db, decir):
    decir("compré zapatillas 90000 con la amex", _ia((90000, SUPER, "amex")))
    assert decir("no, fue con la visa") == "¿Con qué tarjeta fue?" + MENU_VISAS
    decir("2")
    decir("sí")
    assert _compras(db) == [(90000, VISA_SAN, HOY)]


def test_una_compra_nueva_no_es_una_correccion(db, decir):
    decir("compré zapatillas 90000 con la visa santander", _ia((90000, SUPER, "visa santander")))
    assert decir("no, compré medias 5000 con la amex", _ia((5000, SUPER, "amex"))).startswith("$5.000")
