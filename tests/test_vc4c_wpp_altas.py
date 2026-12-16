# -*- coding: utf-8 -*-
"""
Pruebas de V4c: cuentas nuevas por WhatsApp.

10A: "abrí una cuenta en Brubank con 50000" pregunta "¿Creo la cuenta Brubank con
$50.000?" y con un Sí la crea con ese saldo. Si la billetera existe y no tiene cuenta en
esa moneda, la cuenta nueva va adentro ("Mercado Pago · Dólares").
5A: un gasto o ingreso que nombra una billetera sin cuenta en esa moneda, o una entidad
sin cargar, pregunta "1. Crearla / 2. Era otra de tus cuentas" (o "¿La creo?" si no hay
ninguna cuenta en esa moneda).
Escenario de V4a: Galicia (Pesos, Dólares, Ahorro y un plazo fijo), Mercado Pago
(Disponible y la reserva Vacaciones) y Santander. Sin IA real: respuestas fijas.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import Billetera, TipoCuenta
from app.models.contenedor import Contenedor, OrigenContenedor
from app.models.transaccion import TipoTransaccion
from app.models.usuario import Moneda
from app.routers.whatsapp.alta_cuenta_wpp import (
    TEXTO_ALTA_FALTA_DATO,
    buscar_contenedor,
    detectar_alta,
)
from app.services.wpp_interactivos import armar_interactivo
from tests.test_cuenta_inventada_m2d3 import _resp_grabacion, _seed_catalogo
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _cuenta,
    _enviar,
    _escenario,
    _ia,
    _renombrar_contenedor,
    _ultima_tx,
    _usuario,
    _entorno_seguro,
    db_fixture,
)
from tests.wpp_familias_helpers import instalar_enviados

_ = (_FIXTURES, _entorno_seguro, db_fixture)

NADA = {
    "intent": "desconocido",
    "entidades": {},
    "confianza": 1.0,
    "respuesta_usuario": "No te entendí.",
}


def _cantidad_cuentas(db: Session) -> int:
    """Cantidad de cuentas en la base."""
    return db.execute(select(func.count(Billetera.id))).scalar()


def _cuenta_por_nombre(
    db: Session, nombre: str, moneda: Moneda, entidad: str | None = None
) -> Billetera | None:
    """Cuenta por nombre, moneda y entidad (si se pasa)."""
    db.expire_all()
    q = select(Billetera).where(Billetera.nombre == nombre, Billetera.moneda == moneda)
    if entidad:
        q = q.where(Billetera.entidad_id == entidad)
    return db.execute(q).scalars().first()


def _ingreso_usd(monto: float, billetera: str) -> dict:
    """Respuesta fija de la IA para un ingreso en dólares."""
    r = _resp_grabacion(monto, "Sueldo", "Cobro", billetera=billetera)
    r["entidades"]["moneda"] = "USD"
    r["entidades"]["tipo"] = "ingreso"
    r["entidades"]["billetera_destino"] = billetera
    return r


def _solo_pesos(db: Session) -> dict:
    """Mercado Pago y Santander, las dos solo en pesos (ninguna cuenta en dólares)."""
    _seed_catalogo(db)
    u = _usuario(db, "c5")
    disp = _cuenta(db, u, "Disponible", 0, entidad_id="mercadopago", es_principal=True)
    _renombrar_contenedor(db, disp, "Mercado Pago")
    _cuenta(db, u, "Santander", 1, entidad_id="santander")
    db.expire_all()
    return {"usuario": u, "disponible": disp}


# ---------------------------------------------------------------------------
# DU: el detector de altas y el buscador de billeteras
# ---------------------------------------------------------------------------


def test_du1_detecta_donde_cuanto_y_moneda():
    """DU1: dónde, cuánto y moneda (pesos salvo que diga dólares)."""
    casos = {
        "abrí una cuenta en Brubank con 50000": ("brubank", Decimal("50000"), "ARS"),
        "creá una cuenta en dólares en galicia con 300": ("galicia", Decimal("300"), "USD"),
        "abri una cuenta nueva en mercado pago con 20 mil": (
            "mercado pago", Decimal("20000"), "ARS",
        ),
        "nueva billetera ualá 15000": ("uala", Decimal("15000"), "ARS"),
        "agregá una cuenta de banco nacion con 1000 dolares": (
            "banco nacion", Decimal("1000"), "USD",
        ),
        "me hice una cuenta en lemon con 100 usd": ("lemon", Decimal("100"), "USD"),
        "tengo una cuenta nueva en prex con 2000": ("prex", Decimal("2000"), "ARS"),
    }
    for texto, (donde, monto, moneda) in casos.items():
        p = detectar_alta(texto)
        assert p is not None, texto
        assert (p["donde"], p["monto"], p["moneda"]) == (donde, monto, moneda), texto
    falta = detectar_alta("abrí una cuenta en brubank")
    assert falta == {"donde": "brubank", "monto": None, "moneda": "ARS"}
    assert detectar_alta("abrí una cuenta con 5000")["donde"] is None


def test_du2_no_es_un_alta():
    """DU2: gastos, pases, metas y preguntas no son altas."""
    for texto in (
        "gasté 5000 en el kiosco",
        "pasé 5000 de galicia a mp",
        "creá una meta viaje con 5000",
        "cuánto tengo en galicia",
        "pagué 3000 para abrir una cuenta",
    ):
        assert detectar_alta(texto) is None, texto


def test_du3_buscar_billetera_por_nombre_alias_y_entidad(db):
    """DU3: 'mp', 'banco galicia' y 'Santander' encuentran su billetera; 'brubank' no."""
    esc = _escenario(db)
    uid = esc["usuario"].id
    assert buscar_contenedor(db, uid, "mp").id == esc["disponible"].contenedor_id
    assert buscar_contenedor(db, uid, "banco galicia").id == esc["pesos"].contenedor_id
    assert buscar_contenedor(db, uid, "Santander").id == esc["santander"].contenedor_id
    assert buscar_contenedor(db, uid, "brubank") is None


# ---------------------------------------------------------------------------
# AL: alta de cuenta con saldo (10A)
# ---------------------------------------------------------------------------


def test_al1_billetera_nueva_con_saldo(db, monkeypatch):
    """AL1: Brubank no existe: pregunta, con Sí la crea con $50.000 desde hoy."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "abrí una cuenta en brubank con 50000")
    assert enviados[-1] == "¿Creo la cuenta Brubank con $50.000?"
    assert _cuenta_por_nombre(db, "Brubank", Moneda.ARS) is None
    _enviar(TEL, "sí")
    assert enviados[-1] == "Listo. Creé Brubank con $50.000."
    b = _cuenta_por_nombre(db, "Brubank", Moneda.ARS)
    assert b is not None
    assert b.saldo_actual == Decimal("50000") and b.saldo_inicial == Decimal("50000")
    assert b.fecha_saldo == date(2026, 11, 19) and b.tiene_punto_partida is True
    assert b.tipo_cuenta == TipoCuenta.DIA_A_DIA and b.entidad_id == "brubank"
    assert db.get(Contenedor, b.contenedor_id).nombre == "Brubank"
    assert _ultima_tx(db) is None


def test_al2_cuenta_en_dolares_dentro_de_la_billetera(db, monkeypatch):
    """AL2: Mercado Pago sin dólares: crea Mercado Pago · Dólares adentro de Mercado Pago."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "creá una cuenta en dólares en mercado pago con 300")
    assert enviados[-1] == "¿Creo la cuenta Mercado Pago · Dólares con US$300?"
    _enviar(TEL, "si")
    assert enviados[-1] == "Listo. Creé Mercado Pago · Dólares con US$300."
    b = _cuenta_por_nombre(db, "Dólares", Moneda.USD, "mercadopago")
    assert b is not None and b.contenedor_id == esc["disponible"].contenedor_id
    assert b.saldo_actual == Decimal("300") and b.principal_de_moneda is True
    assert b.nombre_visible == "Mercado Pago · Dólares"


def test_al3_ya_tiene_cuenta_en_esa_moneda(db, monkeypatch):
    """AL3: Galicia ya tiene pesos: no crea nada ni deja pregunta abierta."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad_cuentas(db)
    _enviar(TEL, "abrí una cuenta en galicia con 1000")
    assert enviados[-1] == "Ya tenés Galicia · Pesos."
    _enviar(TEL, "sí")
    assert _cantidad_cuentas(db) == antes


def test_al4_falta_donde_o_cuanto(db, monkeypatch):
    """AL4: sin monto o sin billetera, explica cómo mandarlo y no crea nada."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad_cuentas(db)
    for texto in ("abrí una cuenta en brubank", "abrí una cuenta con 5000"):
        _enviar(TEL, texto)
        assert enviados[-1] == TEXTO_ALTA_FALTA_DATO
    assert enviados[-1] == (
        "Para crearla mandame dónde y cuánto, así: _abrí una cuenta en Brubank con 50000_."
    )
    assert _cantidad_cuentas(db) == antes


def test_al5_no_la_crea(db, monkeypatch):
    """AL5: con No, no crea nada."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad_cuentas(db)
    _enviar(TEL, "nueva billetera lemon 100 dolares")
    assert enviados[-1] == "¿Creo la cuenta Lemon con US$100?"
    _enviar(TEL, "no")
    assert enviados[-1] == "Listo, no la creo."
    assert _cantidad_cuentas(db) == antes


def test_al6_otro_mensaje_cierra_la_pregunta(db, monkeypatch):
    """AL6: si en vez de contestar manda un gasto, se anota el gasto y no se crea la cuenta."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad_cuentas(db)
    _enviar(TEL, "abrí una cuenta en brubank con 50000")
    _ia(monkeypatch, _resp_grabacion(2000.0, "Kiosco", "Kiosco"))
    _enviar(TEL, "gasté 2000 en el kiosco")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["pesos"].id
    assert enviados[-1] == "Listo, anoté $2.000 en Kiosco desde Galicia · Pesos."
    _ia(monkeypatch, NADA)
    _enviar(TEL, "sí")
    assert _cantidad_cuentas(db) == antes


def test_al7_botones_si_no_y_reglas_de_texto():
    """AL7: las preguntas nuevas salen con botones Sí y No y los textos pasan las reglas."""
    for pregunta in (
        "¿Creo la cuenta Brubank con $50.000?",
        "Mercado Pago no tiene cuenta en dólares. ¿La creo?",
    ):
        res = armar_interactivo(pregunta)
        assert res is not None and res["type"] == "button", pregunta
        titulos = [b["reply"]["title"] for b in res["action"]["buttons"]]
        assert titulos == ["Sí", "No"]
    for texto in (
        "¿Creo la cuenta Mercado Pago · Dólares con US$300?",
        "Listo. Creé Mercado Pago · Dólares con US$300.",
        "Listo, no la creo.",
        "Ya tenés Galicia · Pesos.",
        TEXTO_ALTA_FALTA_DATO,
        "Mercado Pago no tiene cuenta en dólares.\n1. Crearla\n2. Era otra de tus cuentas",
        "No tenés Brubank cargada.\n1. Crearla\n2. Era otra de tus cuentas",
    ):
        assert problemas_texto_wpp(texto) == [], texto


# ---------------------------------------------------------------------------
# CR: "1. Crearla / 2. Era otra de tus cuentas" (5A)
# ---------------------------------------------------------------------------


def test_cr1_ingreso_en_dolares_crearla(db, monkeypatch):
    """CR1: ingreso en dólares a Mercado Pago (solo pesos): Crearla y lo anota ahí."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _ingreso_usd(100.0, "Mercado Pago"))
    _enviar(TEL, "cobré 100 dólares en mercado pago")
    assert enviados[-1] == (
        "Mercado Pago no tiene cuenta en dólares.\n1. Crearla\n2. Era otra de tus cuentas"
    )
    assert _ultima_tx(db) is None
    _ia(monkeypatch, NADA)
    _enviar(TEL, "1")
    assert enviados[-1] == (
        "Listo, anoté un ingreso de US$100 en Mercado Pago · Dólares (Sueldo)."
    )
    b = _cuenta_por_nombre(db, "Dólares", Moneda.USD, "mercadopago")
    assert b is not None and b.contenedor_id == esc["disponible"].contenedor_id
    assert b.tiene_punto_partida is False and b.saldo_actual == Decimal("100")
    tx = _ultima_tx(db)
    assert tx.billetera_id == b.id and tx.tipo == TipoTransaccion.INGRESO


def test_cr2_era_otra_muestra_el_menu(db, monkeypatch):
    """CR2: Era otra muestra las cuentas en dólares; como no es la nombrada, confirma antes."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    antes = _cantidad_cuentas(db)
    _ia(monkeypatch, _ingreso_usd(150.0, "Santander"))
    _enviar(TEL, "cobré 150 dólares en santander")
    assert enviados[-1] == (
        "Santander no tiene cuenta en dólares.\n1. Crearla\n2. Era otra de tus cuentas"
    )
    _ia(monkeypatch, NADA)
    _enviar(TEL, "2")
    assert enviados[-1] == "¿A qué cuenta entró?\n1. Galicia · Dólares"
    _enviar(TEL, "1")
    assert enviados[-1] == "¿Anoto un ingreso de US$150 en Galicia · Dólares (Sueldo)?"
    _enviar(TEL, "sí")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["dolares"].id
    assert _cantidad_cuentas(db) == antes


def test_cr3_gasto_con_entidad_sin_cargar(db, monkeypatch):
    """CR3: 'con brubank' sin Brubank cargada: Crearla la crea sin saldo y anota el gasto."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(5000.0, "Kiosco", "Kiosco", billetera="Brubank"))
    _enviar(TEL, "gasté 5000 en el kiosco con brubank")
    assert enviados[-1] == (
        "No tenés Brubank cargada.\n1. Crearla\n2. Era otra de tus cuentas"
    )
    _ia(monkeypatch, NADA)
    _enviar(TEL, "creala")
    assert enviados[-1] == (
        "Listo, anoté $5.000 en Kiosco desde Brubank.\nBrubank quedó en negativo."
    )
    b = _cuenta_por_nombre(db, "Brubank", Moneda.ARS)
    assert b is not None and b.entidad_id == "brubank"
    assert b.tiene_punto_partida is False and b.fecha_saldo is None
    assert b.saldo_actual == Decimal("-5000")


def test_cr4_gasto_en_dolares_desde_pesos_sigue_igual(db, monkeypatch):
    """CR4: gasto en dólares con Mercado Pago (solo pesos) sigue preguntando los pesos."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    antes = _cantidad_cuentas(db)
    resp = _resp_grabacion(20.0, "Delivery", "Pedido", billetera="Mercado Pago")
    resp["entidades"]["moneda"] = "USD"
    _ia(monkeypatch, resp)
    _enviar(TEL, "gasté 20 dólares en amazon con mercado pago")
    assert enviados[-1] == (
        "US$20 en Delivery desde Mercado Pago · Disponible. ¿Cuántos pesos te cobraron?"
    )
    assert _cantidad_cuentas(db) == antes


def test_cr5_sin_cuentas_en_esa_moneda_la_creo(db, monkeypatch):
    """CR5: sin ninguna cuenta en dólares: '¿La creo?' y con Sí crea y anota."""
    esc = _solo_pesos(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _ingreso_usd(80.0, "Mercado Pago"))
    _enviar(TEL, "cobré 80 dólares en mercado pago")
    assert enviados[-1] == "Mercado Pago no tiene cuenta en dólares. ¿La creo?"
    _ia(monkeypatch, NADA)
    _enviar(TEL, "sí")
    b = _cuenta_por_nombre(db, "Dólares", Moneda.USD, "mercadopago")
    assert b is not None and b.contenedor_id == esc["disponible"].contenedor_id
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == b.id and tx.monto == Decimal("80")


def test_cr6_cancelar_no_crea_ni_anota(db, monkeypatch):
    """CR6: con No (o cancelar) no crea la cuenta ni anota."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    antes = _cantidad_cuentas(db)
    _ia(monkeypatch, _ingreso_usd(60.0, "Mercado Pago"))
    _enviar(TEL, "cobré 60 dólares en mercado pago")
    _ia(monkeypatch, NADA)
    _enviar(TEL, "no")
    assert enviados[-1] == "Listo, no lo anoto."
    assert _cantidad_cuentas(db) == antes and _ultima_tx(db) is None


def test_cr7_numero_fuera_de_la_lista(db, monkeypatch):
    """CR7: un número fuera de la lista lo dice y la pregunta sigue abierta."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _ingreso_usd(70.0, "Mercado Pago"))
    _enviar(TEL, "cobré 70 dólares en mercado pago")
    _ia(monkeypatch, NADA)
    _enviar(TEL, "3")
    assert enviados[-1] == "Ese número no está en la lista. Elegí del 1 al 2."
    _enviar(TEL, "1")
    b = _cuenta_por_nombre(db, "Dólares", Moneda.USD, "mercadopago")
    assert b is not None and _ultima_tx(db).billetera_id == b.id


def test_cr8_cuenta_nombrada_de_otra_moneda_sigue_igual(db, monkeypatch):
    """CR8: nombrar una cuenta (no la billetera) de otra moneda sigue con 'Elegí otra'."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _ingreso_usd(90.0, "Disponible"))
    _enviar(TEL, "cobré 90 dólares en disponible")
    assert enviados[-1] == (
        "Mercado Pago · Disponible es en pesos y el ingreso es en dólares. Elegí otra:\n"
        "1. Galicia · Dólares"
    )


def test_cr9_entidad_con_dos_billeteras_no_ofrece_crearla(db, monkeypatch):
    """CR9: con dos billeteras de Galicia (una separada) no dice 'No tenés Galicia cargada'."""
    _seed_catalogo(db)
    u = _usuario(db, "c9")
    pesos = _cuenta(db, u, "Pesos", 0, entidad_id="galicia", es_principal=True)
    _renombrar_contenedor(db, pesos, "Galicia")
    otra = Contenedor(
        usuario_id=u.id,
        nombre="Galicia",
        entidad_id="galicia",
        es_efectivo=False,
        orden=9,
        origen=OrigenContenedor.SEPARADA,
    )
    db.add(otra)
    db.flush()
    _cuenta(db, u, "Sueldo", 1, entidad_id="galicia", contenedor_id=otra.id)
    db.expire_all()
    enviados = instalar_enviados(monkeypatch)
    antes = _cantidad_cuentas(db)
    _ia(monkeypatch, _ingreso_usd(40.0, "Galicia"))
    _enviar(TEL, "cobré 40 dólares en galicia")
    assert "cargada" not in enviados[-1]
    assert "Crearla" not in enviados[-1] and "¿La creo?" not in enviados[-1]
    assert _cantidad_cuentas(db) == antes


def test_cr10_billetera_con_esa_moneda_y_otro_nombre_no_ofrece_crearla(db, monkeypatch):
    """CR10: Galicia renombrada Mi banco ya tiene dólares: 'en galicia' no ofrece crear otra."""
    esc = _escenario(db)
    _renombrar_contenedor(db, db.get(Billetera, esc["pesos"].id), "Mi banco")
    db.expire_all()
    enviados = instalar_enviados(monkeypatch)
    antes = _cantidad_cuentas(db)
    _ia(monkeypatch, _ingreso_usd(30.0, "Galicia"))
    _enviar(TEL, "cobré 30 dólares en galicia")
    assert "Crearla" not in enviados[-1] and "¿La creo?" not in enviados[-1]
    assert _cantidad_cuentas(db) == antes
