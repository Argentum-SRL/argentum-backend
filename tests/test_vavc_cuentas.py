# -*- coding: utf-8 -*-
"""
Pruebas del paso VA + VC del bloque de varias cuentas (09/12/2026).

VA (D-FS): el usuario ya no elige la fecha del saldo. El punto de partida es el día
del alta (un plazo fijo conserva su fecha de constitución) y no hay rutas para
moverla.
VC: nombres de cuenta únicos dentro de cada billetera; cambiar el nombre de una
cuenta o billetera por WhatsApp; pases por nombre de cuenta con o sin billetera
("ahorro de galicia", "gimnasio en mp", "de mp pasá..."); y pase propio vs pago a
otra persona.

Escenario (el de V4a más dos apartados en Mercado Pago): Galicia (Pesos principal,
Dólares, Ahorro apartado y un plazo fijo), Mercado Pago (Disponible, Vacaciones,
Gimnasio y Ahorro) y Santander.
"""
from __future__ import annotations

import importlib
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.contenedor import Contenedor
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.routers.whatsapp import pase_o_persona
from app.routers.whatsapp.renombrar_cuenta_wpp import detectar_renombrar
from app.routers.whatsapp.transferencias_texto import extraer_transferencias
from app.services import contenedores_service, saldo_billetera_service
from tests.test_cuenta_inventada_m2d3 import _entorno_seguro, _enviar, db_fixture
from tests.test_vc4a_wpp_cuentas import TEL, _cuenta, _escenario
from tests.wpp_familias_helpers import instalar_enviados

# Fixtures de las pruebas de cuenta inventada: base SQLite y entorno sin internet
_FIXTURES = (_entorno_seguro, db_fixture)

HOY = date(2026, 11, 19)
AVISO_PAGOS = "Si te acordás para qué era, decime _era el súper_ y lo cambio."


def _escenario_vc(db: Session) -> dict:
    """Escenario de V4a más Gimnasio y Ahorro dentro de Mercado Pago."""
    esc = _escenario(db)
    esc["gimnasio"] = _cuenta(
        db, esc["usuario"], "Gimnasio", 7, entidad_id="mercadopago",
        saldo=Decimal("40000"), tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
    )
    esc["ahorro_mp"] = _cuenta(
        db, esc["usuario"], "Ahorro", 8, entidad_id="mercadopago",
        saldo=Decimal("10000"), tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
    )
    db.expire_all()
    return esc


class _IA:
    """Registra si se llamó a la IA (y falla si se la llama)."""

    def __init__(self, monkeypatch):
        from app.services import ai_service

        self.llamadas = 0

        def _no(*_a, **_kw):
            self.llamadas += 1
            raise RuntimeError("IA no disponible en la prueba")

        monkeypatch.setattr(ai_service, "procesar_mensaje", _no)


def _mandar(monkeypatch, texto: str) -> tuple[list[str], _IA]:
    """Manda un mensaje y devuelve lo que contestó el bot y el contador de la IA."""
    enviados = instalar_enviados(monkeypatch)
    ia = _IA(monkeypatch)
    _enviar(TEL, texto)
    return enviados, ia


def _nombre(db: Session, b: Billetera) -> str:
    db.expire_all()
    return db.get(Billetera, b.id).nombre


def _saldo(db: Session, b: Billetera) -> Decimal:
    db.expire_all()
    return db.get(Billetera, b.id).saldo_actual


def _pases(db: Session) -> list[TransferenciaInterna]:
    return list(db.execute(select(TransferenciaInterna)).scalars().all())


def _gastos_personas(db: Session) -> list[Transaccion]:
    """Gastos anotados como pago a otra persona."""
    return list(
        db.execute(
            select(Transaccion).where(Transaccion.descripcion == "Pago a otra persona")
        ).scalars().all()
    )


@pytest.fixture
def cliente(db):
    """TestClient con la base de la prueba y el usuario del escenario."""
    estado = {}

    def _usuario():
        return estado["usuario"]

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = _usuario
    try:
        yield TestClient(app), estado
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# VA: la fecha del saldo la pone el sistema
# ---------------------------------------------------------------------------


def test_va1_alta_con_saldo_arranca_hoy_y_plazo_fijo_conserva_su_fecha(db, cliente):
    """VA1: con saldo, la fecha del saldo es hoy aunque pidan otra; plazo fijo, su inicio."""
    esc = _escenario_vc(db)
    client, estado = cliente
    estado["usuario"] = esc["usuario"]
    r = client.post(
        "/billeteras",
        json={
            "nombre": "Brubank",
            "moneda": "ARS",
            "saldo_inicial": "50000",
            "fecha_saldo": (HOY - timedelta(days=40)).isoformat(),
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["fecha_saldo"] == HOY.isoformat()
    assert r.json()["fecha_saldo_efectiva"] == HOY.isoformat()
    cont_galicia = db.get(Billetera, esc["pesos"].id).contenedor_id
    r = client.post(
        "/billeteras",
        json={
            "nombre": "Plazo fijo 2",
            "moneda": "ARS",
            "saldo_inicial": "0",
            "contenedor_id": str(cont_galicia),
            "tipo_cuenta": "inversion",
            "es_inversion": True,
            "tna": "30",
            "pf_monto": "100000",
            "pf_fecha_constitucion": (HOY - timedelta(days=5)).isoformat(),
            "pf_fecha_vencimiento": (HOY + timedelta(days=25)).isoformat(),
            "pf_modalidad": "tradicional",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["fecha_saldo"] == (HOY - timedelta(days=5)).isoformat()


def test_va2_ya_no_hay_rutas_ni_servicio_para_mover_la_fecha():
    """VA2: sin rutas de fecha del saldo, sin fecha_saldo_service y sin mover_fecha_saldo."""
    rutas = {getattr(r, "path", "") for r in app.routes}
    assert not any("fecha-saldo" in r for r in rutas)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.services.fecha_saldo_service")
    assert not hasattr(saldo_billetera_service, "mover_fecha_saldo")


# ---------------------------------------------------------------------------
# VN: nombres únicos dentro de cada billetera
# ---------------------------------------------------------------------------


def test_vn1_nombre_tomado_sin_mirar_mayusculas_ni_tildes(db):
    """VN1: 'gimnasio' y 'GIMNASIO' chocan con Gimnasio; otra billetera no choca."""
    esc = _escenario_vc(db)
    cont_mp = db.get(Billetera, esc["disponible"].id).contenedor_id
    cont_gal = db.get(Billetera, esc["pesos"].id).contenedor_id
    con_nombre = contenedores_service.cuenta_con_nombre
    gim = esc["gimnasio"].id
    assert con_nombre(db, cont_mp, "GIMNASIO").id == gim
    assert con_nombre(db, cont_mp, " gimnasio ").id == gim
    assert con_nombre(db, cont_mp, "Gimnasio", excluir_id=gim) is None
    assert con_nombre(db, cont_gal, "Gimnasio") is None
    assert con_nombre(db, cont_mp, "vacaciónes").id == esc["vacaciones"].id
    assert (
        contenedores_service.texto_nombre_tomado(" Súper ", "Mercado Pago")
        == "Ya tenés una cuenta Súper en Mercado Pago. Usá otro nombre."
    )


def test_vn2_web_no_deja_dos_cuentas_con_el_mismo_nombre(db, cliente):
    """VN2: alta y cambio de nombre en la web con un nombre que ya usa otra cuenta: 400."""
    esc = _escenario_vc(db)
    client, estado = cliente
    estado["usuario"] = esc["usuario"]
    cont_mp = db.get(Billetera, esc["disponible"].id).contenedor_id
    antes = db.execute(select(Billetera)).scalars().all()
    r = client.post(
        "/billeteras",
        json={
            "nombre": "vacaciones",
            "moneda": "ARS",
            "saldo_inicial": "0",
            "contenedor_id": str(cont_mp),
        },
    )
    assert r.status_code == 400
    assert "Ya tenés una cuenta vacaciones en Mercado Pago. Usá otro nombre." in r.text
    assert len(db.execute(select(Billetera)).scalars().all()) == len(antes)
    r = client.patch(f"/billeteras/{esc['gimnasio'].id}", json={"nombre": "Vacaciones"})
    assert r.status_code == 400
    assert "Ya tenés una cuenta Vacaciones en Mercado Pago. Usá otro nombre." in r.text
    assert _nombre(db, esc["gimnasio"]) == "Gimnasio"
    r = client.patch(f"/billeteras/{esc['gimnasio'].id}", json={"nombre": "Gimnasio"})
    assert r.status_code == 200
    r = client.patch(f"/billeteras/{esc['gimnasio'].id}", json={"nombre": "Ahorro"})
    assert r.status_code == 400
    r = client.patch(f"/billeteras/{esc['ahorro'].id}", json={"nombre": "Súper"})
    assert r.status_code == 200
    assert _nombre(db, esc["ahorro"]) == "Súper"


# ---------------------------------------------------------------------------
# VR: cambiar nombres por WhatsApp
# ---------------------------------------------------------------------------


def test_vr1_detectar_renombrar():
    """VR1: el pedido y el nombre nuevo tal como lo escribió la persona."""
    assert detectar_renombrar("renombrá gimnasio a Súper en mp") == {
        "viejo": "gimnasio", "nuevo": "Súper en mp", "donde": None,
    }
    assert detectar_renombrar("cambiale el nombre a la cuenta gimnasio por súper") == {
        "viejo": "gimnasio", "nuevo": "súper", "donde": None,
    }
    assert detectar_renombrar("en mp renombrá gimnasio a súper")["donde"] == "mp"
    assert detectar_renombrar("gasté 5000 en el súper") is None
    assert detectar_renombrar("renombrá gimnasio") is None


@pytest.mark.parametrize(
    "texto, clave, nombre_final, respuesta",
    [
        ("renombrá gimnasio a súper en mp", "gimnasio", "Súper",
         "Listo. Ahora se llama Mercado Pago · Súper."),
        ("renombrá gimnasio de mp a Súper", "gimnasio", "Súper",
         "Listo. Ahora se llama Mercado Pago · Súper."),
        ("en mp renombrá gimnasio a súper", "gimnasio", "Súper",
         "Listo. Ahora se llama Mercado Pago · Súper."),
        ("cambiale el nombre a gimnasio por súper", "gimnasio", "Súper",
         "Listo. Ahora se llama Mercado Pago · Súper."),
        ("renombrá ahorro a fondo de emergencia en galicia", "ahorro", "Fondo de emergencia",
         "Listo. Ahora se llama Galicia · Fondo de emergencia."),
        ("renombrá la cuenta pesos de galicia a sueldo", "pesos", "Sueldo",
         "Listo. Ahora se llama Galicia · Sueldo."),
        ("renombrá gimnasio a vacaciones", "gimnasio", "Gimnasio",
         "Ya tenés una cuenta Vacaciones en Mercado Pago. Usá otro nombre."),
        ("renombrá gimnasio a gimnasio", "gimnasio", "Gimnasio",
         "Ya se llama Mercado Pago · Gimnasio."),
    ],
)
def test_vr2_renombrar_cuenta(db, monkeypatch, texto, clave, nombre_final, respuesta):
    """VR2: cambia el nombre directo, sin IA, o explica por qué no."""
    esc = _escenario_vc(db)
    enviados, ia = _mandar(monkeypatch, texto)
    assert enviados[-1] == respuesta
    assert _nombre(db, esc[clave]) == nombre_final
    assert ia.llamadas == 0


def test_vr3_billetera_y_cuenta_unica(db, monkeypatch):
    """VR3: 'mp' cambia la billetera; Santander (una sola cuenta) cambia las dos."""
    esc = _escenario_vc(db)
    enviados, _ = _mandar(monkeypatch, "renombrá mp a mercado pago")
    assert enviados[-1] == "Listo. Ahora se llama Mercado pago."
    db.expire_all()
    cont_mp = db.get(Contenedor, db.get(Billetera, esc["disponible"].id).contenedor_id)
    assert cont_mp.nombre == "Mercado pago"
    assert _nombre(db, esc["disponible"]) == "Disponible"
    enviados, _ = _mandar(monkeypatch, "renombrá santander a santander río")
    assert enviados[-1] == "Listo. Ahora se llama Santander río."
    db.expire_all()
    s = db.get(Billetera, esc["santander"].id)
    assert s.nombre == "Santander río"
    assert db.get(Contenedor, s.contenedor_id).nombre == "Santander río"


def test_vr4_ambigua_pregunta_y_responde_con_numero(db, monkeypatch):
    """VR4: 'ahorro' está en Galicia y en Mercado Pago: pregunta y el 2 cambia esa."""
    esc = _escenario_vc(db)
    enviados, _ = _mandar(monkeypatch, "renombrá ahorro a fondo de emergencia")
    assert enviados[-1].startswith("¿A cuál le cambio el nombre?\n1. ")
    lineas = enviados[-1].split("\n")[1:]
    assert sorted(lineas) == ["1. Mercado Pago · Ahorro", "2. Galicia · Ahorro"] or sorted(
        lineas
    ) == ["1. Galicia · Ahorro", "2. Mercado Pago · Ahorro"]
    elegido = esc["ahorro"] if lineas[1].endswith("Galicia · Ahorro") else esc["ahorro_mp"]
    otro = esc["ahorro_mp"] if elegido is esc["ahorro"] else esc["ahorro"]
    enviados, _ = _mandar(monkeypatch, "7")
    assert enviados[-1] == "Ese número no está en la lista. Elegí del 1 al 2."
    enviados, _ = _mandar(monkeypatch, "2")
    assert enviados[-1].startswith("Listo. Ahora se llama ")
    assert enviados[-1].endswith(" · Fondo de emergencia.")
    assert _nombre(db, elegido) == "Fondo de emergencia"
    assert _nombre(db, otro) == "Ahorro"


def test_vr5_no_encontrada_y_cancelar(db, monkeypatch):
    """VR5: una cuenta que no existe explica cómo pedirlo; 'cancelar' no cambia nada."""
    esc = _escenario_vc(db)
    enviados, _ = _mandar(monkeypatch, "renombrá pepe a juan")
    assert enviados[-1] == (
        "No encontré esa cuenta. Mandámelo así: _renombrá gimnasio a súper en mp_."
    )
    _mandar(monkeypatch, "renombrá ahorro a fondo")
    enviados, _ = _mandar(monkeypatch, "cancelar")
    assert enviados[-1] == "Listo, no le cambio el nombre."
    assert _nombre(db, esc["ahorro"]) == "Ahorro"
    assert _nombre(db, esc["ahorro_mp"]) == "Ahorro"


# ---------------------------------------------------------------------------
# VP: pases por nombre de cuenta, con o sin billetera
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "texto, origen, destino, respuesta",
    [
        ("pasá 5k de disponible a ahorro en mp", "disponible", "ahorro_mp",
         "Listo. Pasaste $5.000 de Mercado Pago · Disponible a Mercado Pago · Ahorro."),
        ("pasá 5k de disponible a ahorro de mp", "disponible", "ahorro_mp",
         "Listo. Pasaste $5.000 de Mercado Pago · Disponible a Mercado Pago · Ahorro."),
        ("pasá 5k de ahorro de galicia a vacaciones", "ahorro", "vacaciones",
         "Listo. Pasaste $5.000 de Galicia · Ahorro a Mercado Pago · Vacaciones."),
        ("pasá 5k de ahorro en galicia a vacaciones", "ahorro", "vacaciones",
         "Listo. Pasaste $5.000 de Galicia · Ahorro a Mercado Pago · Vacaciones."),
        ("de mp pasá 5k de gimnasio a ahorro", "gimnasio", "ahorro_mp",
         "Listo. Pasaste $5.000 de Mercado Pago · Gimnasio a Mercado Pago · Ahorro."),
        ("pasá 5k de mp gimnasio a mp ahorro", "gimnasio", "ahorro_mp",
         "Listo. Pasaste $5.000 de Mercado Pago · Gimnasio a Mercado Pago · Ahorro."),
        ("pasé 5000 de gimnasio a vacaciones", "gimnasio", "vacaciones",
         "Listo. Pasaste $5.000 de Mercado Pago · Gimnasio a Mercado Pago · Vacaciones."),
    ],
)
def test_vp1_pase_por_nombre_de_cuenta(db, monkeypatch, texto, origen, destino, respuesta):
    """VP1: la cuenta se encuentra por su nombre y su billetera, sin IA."""
    esc = _escenario_vc(db)
    antes_o, antes_d = _saldo(db, esc[origen]), _saldo(db, esc[destino])
    enviados, ia = _mandar(monkeypatch, texto)
    assert enviados[-1] == respuesta
    pases = _pases(db)
    assert len(pases) == 1
    assert pases[0].billetera_origen_id == esc[origen].id
    assert pases[0].billetera_destino_id == esc[destino].id
    assert _saldo(db, esc[origen]) == antes_o - Decimal("5000")
    assert _saldo(db, esc[destino]) == antes_d + Decimal("5000")
    assert ia.llamadas == 0


def test_vp2_ambigua_sin_billetera_pregunta(db, monkeypatch):
    """VP2: 'a ahorro' sin billetera, con dos Ahorro: pregunta cuál y no anota nada."""
    _escenario_vc(db)
    enviados, ia = _mandar(monkeypatch, "pasá 5k de disponible a ahorro")
    assert enviados[-1].startswith(
        "¿A qué cuenta pasaste los $5.000 de Mercado Pago · Disponible?\n"
    )
    assert "Galicia · Ahorro" in enviados[-1] and "Mercado Pago · Ahorro" in enviados[-1]
    assert _pases(db) == []
    assert ia.llamadas == 0


def test_vp3_pasa_imperativo_con_un_solo_lado(db, monkeypatch):
    """VP3: 'pasá 5k a gimnasio' se entiende sin IA y pregunta de dónde salió."""
    _escenario_vc(db)
    enviados, ia = _mandar(monkeypatch, "pasá 5k a gimnasio")
    assert enviados[-1].startswith(
        "¿Desde qué cuenta pasaste los $5.000 a Mercado Pago · Gimnasio?\n1. "
    )
    assert ia.llamadas == 0


def test_vp4_texto_de_los_pases():
    """VP4: billetera al principio, 'la cuenta de...' y 'me pasa' (lo dice otra persona)."""
    hoy = HOY
    it = extraer_transferencias("de mp pasá 5k de gimnasio a ahorro", hoy)[0]
    assert (it["origen"], it["destino"], it.get("ambito")) == ("gimnasio", "ahorro", "mp")
    it = extraer_transferencias("pasé 10000 a la cuenta de mi viejo", hoy)[0]
    assert (it["origen"], it["destino"]) == (None, "viejo")
    it = extraer_transferencias("pasé 5000 a la cuenta de juan desde galicia", hoy)[0]
    assert (it["origen"], it["destino"]) == ("galicia", "juan")
    it = extraer_transferencias("pasé 5000 a mp de galicia", hoy)[0]
    assert (it["origen"], it["destino"]) == ("galicia", "mp")
    assert extraer_transferencias("mi viejo me pasa 5000", hoy) is None


# ---------------------------------------------------------------------------
# VQ: pase propio o pago a otra persona
# ---------------------------------------------------------------------------


def test_vq1_palabras_de_persona():
    """VQ1: familia y amigos son personas; un nombre solo no se sabe; con para qué, la IA."""
    assert pase_o_persona.es_persona("mi primo")
    assert pase_o_persona.es_persona("mamá")
    assert pase_o_persona.es_persona("viejo")
    assert not pase_o_persona.es_persona("juan")
    assert not pase_o_persona.es_persona("galicia")
    assert pase_o_persona.destino_simple("juan")
    assert pase_o_persona.destino_simple("mi hermana")
    assert not pase_o_persona.destino_simple("juan por el asado")
    assert not pase_o_persona.destino_simple("juan 2")
    assert not pase_o_persona.destino_simple("meta de bariloche")
    assert not pase_o_persona.destino_simple("la visa")
    assert not pase_o_persona.destino_simple("caja de ahorro")
    assert not pase_o_persona.destino_simple("kiosco")
    assert pase_o_persona.nombre_para_pregunta("juan") == "Juan"
    assert pase_o_persona.nombre_para_pregunta("la juli") == "Juli"


@pytest.mark.parametrize(
    "texto, cuenta",
    [
        ("pasé 3000 a mi primo", "pesos"),
        ("transferí 3000 a mi hermana", "pesos"),
        ("pasé 3000 a mamá desde mp", "disponible"),
        ("pasé 3000 a la cuenta de mi viejo", "pesos"),
        ("transferí 3000 a mi novia desde santander", "santander"),
    ],
)
def test_vq2_familia_es_gasto_en_pagos_a_personas(db, monkeypatch, texto, cuenta):
    """VQ2: a una persona de la familia o amiga es un gasto, nunca un pase."""
    esc = _escenario_vc(db)
    antes = _saldo(db, esc[cuenta])
    enviados, ia = _mandar(monkeypatch, texto)
    visible = {
        "pesos": "Galicia · Pesos",
        "disponible": "Mercado Pago · Disponible",
        "santander": "Santander",
    }[cuenta]
    assert enviados[-1] == (
        f"Listo, anoté $3.000 en Pagos a personas desde {visible}.\n{AVISO_PAGOS}"
    )
    assert _pases(db) == []
    gastos = _gastos_personas(db)
    assert len(gastos) == 1 and gastos[0].billetera_id == esc[cuenta].id
    assert _saldo(db, esc[cuenta]) == antes - Decimal("3000")
    assert ia.llamadas == 0


def test_vq3_nombre_desconocido_pregunta_y_1_es_gasto(db, monkeypatch):
    """VQ3: 'pasé 5000 de galicia a pedro' pregunta; el 1 anota el gasto desde Galicia."""
    esc = _escenario_vc(db)
    enviados, ia = _mandar(monkeypatch, "pasé 5000 de galicia a pedro")
    assert enviados[-1] == (
        "¿Pedro es otra persona o una cuenta tuya?\n1. Otra persona\n2. Una cuenta mía"
    )
    assert ia.llamadas == 0
    enviados, _ = _mandar(monkeypatch, "1")
    assert enviados[-1] == (
        f"Listo, anoté $5.000 en Pagos a personas desde Galicia · Pesos.\n{AVISO_PAGOS}"
    )
    assert _pases(db) == []
    assert _saldo(db, esc["pesos"]) == Decimal("95000")


def test_vq4_nombre_desconocido_2_pregunta_la_cuenta(db, monkeypatch):
    """VQ4: con el 2 pregunta a qué cuenta fue y con la elegida anota el pase."""
    esc = _escenario_vc(db)
    _mandar(monkeypatch, "pasé 5000 de galicia a pedro")
    enviados, _ = _mandar(monkeypatch, "una cuenta mía")
    assert enviados[-1].startswith("¿A qué cuenta pasaste los $5.000 de Galicia · Pesos?\n1. ")
    assert _gastos_personas(db) == []
    lineas = enviados[-1].split("\n")[1:]
    n = next(i for i, l in enumerate(lineas, 1) if l.endswith("Santander"))
    enviados, _ = _mandar(monkeypatch, str(n))
    assert enviados[-1] == "Listo. Pasaste $5.000 de Galicia · Pesos a Santander."
    assert len(_pases(db)) == 1
    assert _saldo(db, esc["santander"]) == Decimal("55000")


def test_vq5_con_para_que_va_a_la_ia(db, monkeypatch):
    """VQ5: 'pasé 5000 a juan por el asado' lo entiende la IA (categoría del concepto)."""
    _escenario_vc(db)
    _, ia = _mandar(monkeypatch, "pasé 5000 a juan por el asado")
    assert ia.llamadas == 1


def test_vq6_banco_no_cargado_opcion_3_escrita_es_gasto(db, monkeypatch):
    """VQ6: 'Fue un pago a otra persona' escrito no se confunde con 'Era otra de tus cuentas'."""
    esc = _escenario_vc(db)
    enviados, _ = _mandar(monkeypatch, "pasé 20000 de galicia a macro")
    assert enviados[-1].startswith("No tenés Macro cargada.\n1. Crearla")
    enviados, _ = _mandar(monkeypatch, "fue un pago a otra persona")
    assert enviados[-1] == (
        f"Listo, anoté $20.000 en Pagos a personas desde Galicia · Pesos.\n{AVISO_PAGOS}"
    )
    assert _saldo(db, esc["pesos"]) == Decimal("80000")
    assert _pases(db) == []


def test_vq7_opcion_3_sin_origen_usa_la_cuenta_por_defecto(db, monkeypatch):
    """VQ7: sin cuenta de origen, el pago sale de la principal de día a día."""
    esc = _escenario_vc(db)
    _mandar(monkeypatch, "pasé 20000 a macro")
    enviados, _ = _mandar(monkeypatch, "3")
    assert enviados[-1] == (
        f"Listo, anoté $20.000 en Pagos a personas desde Galicia · Pesos.\n{AVISO_PAGOS}"
    )
    gastos = _gastos_personas(db)
    assert len(gastos) == 1 and gastos[0].billetera_id == esc["pesos"].id


# ---------------------------------------------------------------------------
# VF: feriados en las pruebas
# ---------------------------------------------------------------------------


def test_vf1_feriados_sin_base_real_fuera_de_pg():
    """VF1: fuera de tests/pg, leer feriados sin la base real devuelve una lista vacía."""
    from app.services import dias_habiles_service

    assert dias_habiles_service._obtener_feriados_db_sync(2031) == []
