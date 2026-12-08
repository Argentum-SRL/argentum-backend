# -*- coding: utf-8 -*-
"""
Pruebas de V4b: pases por WhatsApp entre billeteras y entre cuentas.

Escenario (el mismo de V4a): Galicia (Pesos principal, Dólares, Ahorro apartado y un
plazo fijo), Mercado Pago (Disponible y la reserva Vacaciones) y Santander.
Reglas: nombrar solo la billetera usa su cuenta principal de esa moneda (5A); un
apartado recibe o manda plata solo si se lo nombra; un plazo fijo no recibe plata y
solo la manda cuando venció (regla de V3c); los textos usan el nombre visible.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import Billetera, TipoCuenta
from app.models.conversacion_wpp import ConversacionWpp
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda
from app.routers.whatsapp.transferencias_cuentas import (
    billeteras_para_transferir,
    unica_de_moneda,
)
from app.services.plazo_fijo_service import TEXTO_PLAZO_FIJO_SIN_MOVER
from tests.test_cuenta_inventada_m2d3 import _entorno_seguro, _enviar, db_fixture
from tests.test_vc4a_wpp_cuentas import TEL, _escenario
from tests.wpp_familias_helpers import instalar_enviados

# Fixtures de las pruebas de cuenta inventada: base SQLite y entorno sin internet
_FIXTURES = (_entorno_seguro, db_fixture)


def _ia_sin_uso(monkeypatch) -> None:
    """Los pases se entienden sin IA: si se la llama, el test falla."""
    from app.services import ai_service

    def _no(*_a, **_kw):
        raise AssertionError("Un pase no tiene que pasar por la IA")

    monkeypatch.setattr(ai_service, "procesar_mensaje", _no)


def _pases(db: Session) -> list[TransferenciaInterna]:
    """Pases anotados, del más viejo al más nuevo."""
    return list(
        db.execute(
            select(TransferenciaInterna).order_by(TransferenciaInterna.fecha_creacion)
        ).scalars().all()
    )


def _saldo(db: Session, b: Billetera) -> Decimal:
    """Saldo guardado de la cuenta, leído de nuevo de la base."""
    db.expire_all()
    return db.get(Billetera, b.id).saldo_actual


def _mandar(db: Session, monkeypatch, texto: str) -> list[str]:
    """Manda un mensaje y devuelve todo lo que contestó el bot."""
    enviados = instalar_enviados(monkeypatch)
    _ia_sin_uso(monkeypatch)
    _enviar(TEL, texto)
    return enviados


# ---------------------------------------------------------------------------
# PU: la cuenta de cada lado del pase
# ---------------------------------------------------------------------------


def test_pu1_unica_de_moneda():
    """PU1: entre varias, la única de día a día o la principal de día a día de esa moneda."""
    dia = SimpleNamespace(
        moneda=Moneda.ARS, tipo_cuenta=TipoCuenta.DIA_A_DIA, principal_de_moneda=False
    )
    apartado = SimpleNamespace(
        moneda=Moneda.ARS, tipo_cuenta=TipoCuenta.APARTADO, principal_de_moneda=False
    )
    dolares = SimpleNamespace(
        moneda=Moneda.USD, tipo_cuenta=TipoCuenta.DIA_A_DIA, principal_de_moneda=True
    )
    assert unica_de_moneda([dia, apartado, dolares], "ARS") is dia
    assert unica_de_moneda([dia, apartado, dolares], Moneda.USD) is dolares
    principal = SimpleNamespace(
        moneda=Moneda.ARS, tipo_cuenta=TipoCuenta.DIA_A_DIA, principal_de_moneda=True
    )
    assert unica_de_moneda([dia, principal, apartado], "ARS") is principal
    assert unica_de_moneda([dia, apartado], None) is None
    inv1 = SimpleNamespace(
        moneda=Moneda.ARS, tipo_cuenta=TipoCuenta.INVERSION, principal_de_moneda=False
    )
    inv2 = SimpleNamespace(
        moneda=Moneda.ARS, tipo_cuenta=TipoCuenta.INVERSION, principal_de_moneda=False
    )
    assert unica_de_moneda([inv1, inv2], "ARS") is None
    assert unica_de_moneda([apartado], "ARS") is apartado


def test_pu2_orden_dia_a_dia_apartados_e_inversiones(db):
    """PU2: para los pases, primero día a día, después apartados y al final inversiones."""
    esc = _escenario(db)
    tipos = [b.tipo_cuenta for b in billeteras_para_transferir(esc["usuario"].id, db)]
    orden = {TipoCuenta.DIA_A_DIA: 0, TipoCuenta.APARTADO: 1, TipoCuenta.INVERSION: 2}
    assert [orden[t] for t in tipos] == sorted(orden[t] for t in tipos)
    assert tipos[0] == TipoCuenta.DIA_A_DIA and tipos[-1] == TipoCuenta.INVERSION


# ---------------------------------------------------------------------------
# PA: pases de punta a punta (sin IA)
# ---------------------------------------------------------------------------


def test_pa1_billeteras_nombradas_van_a_sus_principales(db, monkeypatch):
    """PA1: 'de galicia a mp' pasa de Galicia · Pesos a Mercado Pago · Disponible."""
    esc = _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 50000 de galicia a mp")
    assert enviados[-1] == (
        "Listo. Pasaste $50.000 de Galicia · Pesos a Mercado Pago · Disponible."
    )
    pases = _pases(db)
    assert len(pases) == 1
    assert pases[0].billetera_origen_id == esc["pesos"].id
    assert pases[0].billetera_destino_id == esc["disponible"].id
    assert _saldo(db, esc["pesos"]) == Decimal("50000")
    assert _saldo(db, esc["disponible"]) == Decimal("370000")
    assert _saldo(db, esc["dolares"]) == Decimal("1200")


def test_pa2_a_un_apartado_nombrado(db, monkeypatch):
    """PA2: 'de mp a la reserva vacaciones' pasa de Disponible a la reserva."""
    esc = _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 50000 de mp a la reserva vacaciones")
    assert enviados[-1] == (
        "Listo. Pasaste $50.000 de Mercado Pago · Disponible a Mercado Pago · Vacaciones."
    )
    pases = _pases(db)
    assert len(pases) == 1
    assert pases[0].billetera_origen_id == esc["disponible"].id
    assert pases[0].billetera_destino_id == esc["vacaciones"].id
    assert _saldo(db, esc["vacaciones"]) == Decimal("200000")


def test_pa3_dentro_de_la_misma_billetera(db, monkeypatch):
    """PA3: 'de galicia al ahorro' pasa de Galicia · Pesos a Galicia · Ahorro."""
    esc = _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 30000 de galicia al ahorro")
    assert enviados[-1] == "Listo. Pasaste $30.000 de Galicia · Pesos a Galicia · Ahorro."
    pases = _pases(db)
    assert len(pases) == 1
    assert pases[0].billetera_origen_id == esc["pesos"].id
    assert pases[0].billetera_destino_id == esc["ahorro"].id


def test_pa4_dolares_salen_de_la_cuenta_en_dolares(db, monkeypatch):
    """PA4: 100 dólares 'de galicia a santander' salen de Galicia · Dólares (venta)."""
    esc = _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 100 dólares de galicia a santander")
    assert enviados[-1] == "¿A cuánto vendiste o cuántos pesos entraron en Santander?"
    assert _pases(db) == []
    conv = db.execute(
        select(ConversacionWpp).order_by(ConversacionWpp.fecha.desc())
    ).scalars().first()
    assert conv.slot_filling_estado["billetera_origen_id"] == str(esc["dolares"].id)


def test_pa5_plazo_fijo_no_recibe_plata(db, monkeypatch):
    """PA5: un pase al plazo fijo no se anota y lo dice con el texto de la web."""
    esc = _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 20000 de galicia al plazo fijo")
    assert enviados[-1] == TEXTO_PLAZO_FIJO_SIN_MOVER
    assert _pases(db) == []
    assert _saldo(db, esc["pesos"]) == Decimal("100000")
    assert _saldo(db, esc["pf"]) == Decimal("500000")
    # Sin monto tampoco pregunta cuánto: lo frena antes
    enviados = _mandar(db, monkeypatch, "pasé plata de galicia al plazo fijo")
    assert enviados[-1] == TEXTO_PLAZO_FIJO_SIN_MOVER


def test_pa6_plazo_fijo_sin_vencer_no_manda_plata(db, monkeypatch):
    """PA6: del plazo fijo que vence el 10/12 no sale plata antes."""
    esc = _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 20000 del plazo fijo a galicia")
    assert enviados[-1] == TEXTO_PLAZO_FIJO_SIN_MOVER
    assert _pases(db) == []
    enviados = _mandar(db, monkeypatch, "transferí del plazo fijo a galicia")
    assert enviados[-1] == TEXTO_PLAZO_FIJO_SIN_MOVER
    assert _saldo(db, esc["pf"]) == Decimal("500000")


def test_pa7_plazo_fijo_vencido_manda_plata(db, monkeypatch):
    """PA7: un plazo fijo que ya venció sí manda la plata a la cuenta de día a día."""
    esc = _escenario(db)
    pf = db.get(Billetera, esc["pf"].id)
    pf.pf_fecha_vencimiento = date(2026, 11, 15)
    db.commit()
    enviados = _mandar(db, monkeypatch, "pasé 500000 del plazo fijo a galicia")
    assert enviados[-1] == (
        "Listo. Pasaste $500.000 de Galicia · Plazo fijo a Galicia · Pesos."
    )
    pases = _pases(db)
    assert len(pases) == 1
    assert pases[0].billetera_origen_id == esc["pf"].id
    assert pases[0].billetera_destino_id == esc["pesos"].id


def test_pa8_menu_de_origen_con_dia_a_dia_primero(db, monkeypatch):
    """PA8: sin origen, el menú va con día a día primero, después apartados, sin inversiones."""
    _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 20000 a mp")
    assert enviados[-1].split("\n") == [
        "¿Desde qué cuenta pasaste los $20.000 a Mercado Pago · Disponible?",
        "1. Galicia · Pesos",
        "2. Santander",
        "3. Galicia · Ahorro",
        "4. Mercado Pago · Vacaciones",
    ]
    assert _pases(db) == []


def test_pa8b_destino_nombrado_por_la_billetera_sin_origen(db, monkeypatch):
    """PA8b: 'a galicia' sin origen va a Galicia · Pesos y pregunta de dónde salió."""
    _escenario(db)
    enviados = _mandar(db, monkeypatch, "pasé 20000 a galicia")
    assert enviados[-1].split("\n")[0] == (
        "¿Desde qué cuenta pasaste los $20.000 a Galicia · Pesos?"
    )
    assert _pases(db) == []


def test_pa9_elegir_del_menu_anota_el_pase(db, monkeypatch):
    """PA9: con '2' del menú anota el pase desde Santander."""
    esc = _escenario(db)
    _mandar(db, monkeypatch, "pasé 20000 a mp")
    enviados = _mandar(db, monkeypatch, "2")
    assert enviados[-1] == "Listo. Pasaste $20.000 de Santander a Mercado Pago · Disponible."
    pases = _pases(db)
    assert len(pases) == 1 and pases[0].billetera_origen_id == esc["santander"].id


def test_pa10_varios_pases_en_un_mensaje(db, monkeypatch):
    """PA10: dos pases en un mensaje, los dos desde Galicia · Pesos."""
    esc = _escenario(db)
    enviados = _mandar(
        db, monkeypatch, "pasé 10000 de galicia a mp y 5000 de galicia a santander"
    )
    assert enviados[-1].split("\n") == [
        "Listo. Pasaste:",
        "- $10.000 de Galicia · Pesos a Mercado Pago · Disponible",
        "- $5.000 de Galicia · Pesos a Santander",
    ]
    pases = _pases(db)
    assert len(pases) == 2
    assert {p.billetera_origen_id for p in pases} == {esc["pesos"].id}


def test_pa11_compra_de_dolares_con_nombre_visible(db, monkeypatch):
    """PA11: la compra de dólares sale de Galicia · Pesos y entra en Galicia · Dólares."""
    _escenario(db)
    enviados = _mandar(db, monkeypatch, "compré 100 dólares a 1500")
    assert enviados[-1] == (
        "Salen $150.000 de Galicia · Pesos y entran US$100 a Galicia · Dólares "
        "(a $1.500).\n¿Anoto la compra?"
    )


def test_pa12_la_palabra_pesos_no_elige_la_cuenta_pesos(db, monkeypatch):
    """PA12: 'con pesos de santander' paga la compra desde Santander, no desde Galicia · Pesos."""
    _escenario(db)
    enviados = _mandar(db, monkeypatch, "compré 100 dólares a 1500 con pesos de santander")
    assert enviados[-1].startswith("Salen $150.000 de Santander y entran US$100")


def test_pa13_textos_nuevos_pasan_las_reglas(db, monkeypatch):
    """PA13: los textos de los pases pasan las reglas de WhatsApp."""
    _escenario(db)
    textos = []
    for msg in (
        "pasé 50000 de galicia a mp",
        "pasé 30000 de galicia al ahorro",
        "pasé 20000 de galicia al plazo fijo",
        "pasé 20000 a mp",
    ):
        textos.extend(_mandar(db, monkeypatch, msg))
    for texto in textos:
        assert problemas_texto_wpp(texto) == [], texto
