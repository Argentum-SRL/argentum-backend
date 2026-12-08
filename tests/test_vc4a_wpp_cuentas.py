# -*- coding: utf-8 -*-
"""
Pruebas de V4a: el bot de WhatsApp con varias cuentas dentro de una billetera.

Escenario: Galicia (Pesos principal, Dólares, Ahorro apartado y un plazo fijo),
Mercado Pago (Disponible y la reserva Vacaciones) y Santander (una sola cuenta).
Decisión 5A: nombrar solo la billetera manda el movimiento a su cuenta principal de
esa moneda; nunca a un apartado ni a una inversión; un apartado solo si se lo nombra.
"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import (
    Billetera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.contenedor import Contenedor
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import Transaccion
from app.models.usuario import (
    AuthProvider,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.routers.whatsapp import cuentas_wpp
from app.routers.whatsapp.db_lookups import _obtener_billeteras_activas
from app.routers.whatsapp.resolvers_cascada import (
    _buscar_billetera_en_texto,
    _generar_menu_billeteras,
    resolver_billetera_cascada,
    resolver_tarjeta_cascada,
)
from app.services import ai_service
from app.utils.fecha import TZ_ARGENTINA
from app.utils.telefono import normalizar_telefono_ar
from tests.test_cuenta_inventada_m2d3 import (
    _entorno_seguro,
    _enviar,
    _resp_grabacion,
    _seed_catalogo,
    db_fixture,
)
from tests.wpp_familias_helpers import instalar_enviados

# Fixtures de las pruebas de cuenta inventada: base SQLite y entorno sin internet
_FIXTURES = (_entorno_seguro, db_fixture)

TEL = "+5491155550401"


def _cuenta(db: Session, u: Usuario, nombre: str, minuto: int, **extra) -> Billetera:
    """Crea una cuenta con saldo; las de la misma entidad quedan en la misma billetera."""
    saldo = extra.pop("saldo", Decimal("100000"))
    b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre=nombre,
        moneda=extra.pop("moneda", Moneda.ARS),
        saldo_inicial=saldo,
        saldo_actual=saldo,
        fecha_saldo=date(2026, 11, 1),
        tipo_cuenta=extra.pop("tipo_cuenta", TipoCuenta.DIA_A_DIA),
        fecha_creacion=datetime.combine(
            date(2026, 11, 1), time(10, minuto), tzinfo=TZ_ARGENTINA
        ),
        **extra,
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def _renombrar_contenedor(db: Session, b: Billetera, nombre: str) -> None:
    """Le pone nombre a la billetera que agrupa la cuenta."""
    cont = db.get(Contenedor, b.contenedor_id)
    cont.nombre = nombre
    db.commit()


def _usuario(db: Session, sufijo: str, tel: str = TEL) -> Usuario:
    """Usuario de prueba con teléfono verificado."""
    u = Usuario(
        id=uuid4(),
        nombre="Tester",
        apellido="V4a",
        email=f"vc4a_{sufijo}@argentum.test",
        telefono=tel,
        telefono_normalizado=normalizar_telefono_ar(tel),
        telefono_verificado=True,
        moneda_principal=Moneda.ARS,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        auth_provider=AuthProvider.EMAIL,
    )
    db.add(u)
    db.commit()
    return u


def _escenario(db: Session) -> dict:
    """Galicia con 4 cuentas, Mercado Pago con 2 y Santander con 1."""
    _seed_catalogo(db)
    u = _usuario(db, "a")
    pesos = _cuenta(db, u, "Pesos", 0, entidad_id="galicia", es_principal=True)
    dolares = _cuenta(
        db, u, "Dólares", 1, entidad_id="galicia", moneda=Moneda.USD,
        saldo=Decimal("1200"),
    )
    ahorro = _cuenta(
        db, u, "Ahorro", 2, entidad_id="galicia", saldo=Decimal("200000"),
        tipo_cuenta=TipoCuenta.APARTADO, proposito_apartado=PropositoApartado.AHORRO,
    )
    pf = _cuenta(
        db, u, "Plazo fijo", 3, entidad_id="galicia", saldo=Decimal("500000"),
        tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True, tna=Decimal("30"),
        pf_monto=Decimal("500000"), pf_fecha_constitucion=date(2026, 11, 10),
        pf_fecha_vencimiento=date(2026, 12, 10),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    _renombrar_contenedor(db, pesos, "Galicia")
    disponible = _cuenta(
        db, u, "Disponible", 4, entidad_id="mercadopago", saldo=Decimal("320000")
    )
    vacaciones = _cuenta(
        db, u, "Vacaciones", 5, entidad_id="mercadopago", saldo=Decimal("150000"),
        tipo_cuenta=TipoCuenta.APARTADO, proposito_apartado=PropositoApartado.AHORRO,
    )
    _renombrar_contenedor(db, disponible, "Mercado Pago")
    santander = _cuenta(
        db, u, "Santander", 6, entidad_id="santander", saldo=Decimal("50000")
    )
    db.expire_all()
    return {
        "usuario": u,
        "pesos": pesos,
        "dolares": dolares,
        "ahorro": ahorro,
        "pf": pf,
        "disponible": disponible,
        "vacaciones": vacaciones,
        "santander": santander,
    }


def _pool(db: Session, esc: dict, moneda: Moneda | None = None) -> list[Billetera]:
    """Cuentas que el bot puede usar para un gasto o ingreso."""
    return _obtener_billeteras_activas(esc["usuario"].id, db, moneda=moneda)


def _ultima_tx(db: Session) -> Transaccion | None:
    """Último movimiento anotado."""
    return db.execute(
        select(Transaccion).order_by(Transaccion.fecha_creacion.desc())
    ).scalars().first()


def _resp_saldo(billetera: str | None) -> dict:
    """Respuesta grabada de la IA para una consulta de saldo."""
    r = _resp_grabacion(0.0, "Otros", "saldo", billetera=billetera)
    r["intent"] = "consultar_saldo"
    r["entidades"]["monto"] = None
    return r


# ---------------------------------------------------------------------------
# U: el buscador de cuentas
# ---------------------------------------------------------------------------


def test_u1_nombre_de_la_billetera_va_a_su_principal_de_cada_moneda(db):
    """U1: 'galicia' va a Pesos en pesos y a Dólares en dólares; sin moneda, pregunta."""
    esc = _escenario(db)
    b, cands = resolver_billetera_cascada("galicia", _pool(db, esc, Moneda.ARS))
    assert b.id == esc["pesos"].id and len(cands) == 1
    b, _ = resolver_billetera_cascada("Galicia", _pool(db, esc, Moneda.USD))
    assert b.id == esc["dolares"].id
    b, cands = resolver_billetera_cascada("galicia", _pool(db, esc))
    assert b is None
    assert {c.id for c in cands} == {esc["pesos"].id, esc["dolares"].id}


def test_u2_nombre_visible_exacto(db):
    """U2: 'Galicia · Pesos' y 'galicia pesos' encuentran la cuenta exacta."""
    esc = _escenario(db)
    pool = _pool(db, esc)
    for texto in ("Galicia · Pesos", "galicia pesos", "Mercado Pago · Vacaciones"):
        b, _ = resolver_billetera_cascada(texto, pool)
        assert b is not None, texto
    assert resolver_billetera_cascada("galicia pesos", pool)[0].id == esc["pesos"].id
    assert (
        resolver_billetera_cascada("Mercado Pago · Vacaciones", pool)[0].id
        == esc["vacaciones"].id
    )


def test_u3_alias_va_a_la_cuenta_de_dia_a_dia(db):
    """U3: 'mp' y 'mercado pago' van a Disponible, nunca a la reserva."""
    esc = _escenario(db)
    pool = _pool(db, esc, Moneda.ARS)
    for texto in ("mp", "mercado pago", "merca"):
        b, _ = resolver_billetera_cascada(texto, pool)
        assert b is not None and b.id == esc["disponible"].id, texto


def test_u4_apartado_solo_si_se_lo_nombra(db):
    """U4: 'vacaciones' y 'vacac' van al apartado; 'ahorro' al apartado Ahorro."""
    esc = _escenario(db)
    pool = _pool(db, esc, Moneda.ARS)
    assert resolver_billetera_cascada("vacaciones", pool)[0].id == esc["vacaciones"].id
    assert resolver_billetera_cascada("vacac", pool)[0].id == esc["vacaciones"].id
    assert resolver_billetera_cascada("Ahorro", pool)[0].id == esc["ahorro"].id


def test_u5_contencion_no_elige_un_apartado_antes_que_la_principal(db):
    """U5: con 'Galicia Ahorro' (apartado) y 'Pesos', 'galicia' va a Pesos."""
    _seed_catalogo(db)
    u = _usuario(db, "u5", "+5491155550402")
    pesos = _cuenta(db, u, "Pesos", 0, entidad_id="galicia")
    _cuenta(
        db, u, "Galicia Ahorro", 1, entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO, proposito_apartado=PropositoApartado.AHORRO,
    )
    _renombrar_contenedor(db, pesos, "Galicia")
    db.expire_all()
    pool = _obtener_billeteras_activas(u.id, db, moneda=Moneda.ARS)
    b, _ = resolver_billetera_cascada("galicia", pool)
    assert b is not None and b.id == pesos.id
    b, _ = resolver_billetera_cascada("gali", pool)
    assert b is not None and b.id == pesos.id


def test_u6_plazo_fijo_nunca_esta_entre_las_cuentas_del_bot(db):
    """U6: el plazo fijo no aparece para gastos ni ingresos, aunque se lo nombre."""
    esc = _escenario(db)
    pool = _pool(db, esc)
    assert esc["pf"].id not in {b.id for b in pool}
    assert resolver_billetera_cascada("plazo fijo", pool) == (None, [])


def test_u7_tarjeta_por_el_nombre_de_la_billetera(db):
    """U7: 'la visa del galicia' encuentra la tarjeta pegada a la cuenta Pesos."""
    esc = _escenario(db)
    t = TarjetaCredito(
        id=uuid4(),
        usuario_id=esc["usuario"].id,
        billetera_id=esc["pesos"].id,
        nombre="•••• 1506",
        red=RedTarjeta.VISA,
        moneda=Moneda.ARS,
        dia_cierre=24,
        dia_vencimiento=4,
        estado=EstadoTarjeta.ACTIVA,
    )
    otra = TarjetaCredito(
        id=uuid4(),
        usuario_id=esc["usuario"].id,
        billetera_id=esc["santander"].id,
        nombre="•••• 5077",
        red=RedTarjeta.VISA,
        moneda=Moneda.ARS,
        dia_cierre=20,
        dia_vencimiento=5,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add_all([t, otra])
    db.commit()
    db.expire_all()
    tarjetas = [db.get(TarjetaCredito, t.id), db.get(TarjetaCredito, otra.id)]
    elegida, _ = resolver_tarjeta_cascada("la visa del galicia", tarjetas)
    assert elegida is not None and elegida.id == t.id


def test_u8_la_palabra_pesos_no_nombra_una_cuenta(db):
    """U8: 'gasté 3000 pesos' no elige la cuenta Pesos; 'con galicia' sí elige Galicia · Pesos."""
    esc = _escenario(db)
    pool = _pool(db, esc, Moneda.ARS)
    assert _buscar_billetera_en_texto("gasté 3000 pesos en el super", pool) is None
    b = _buscar_billetera_en_texto("pagué 3000 con galicia", pool)
    assert b is not None and b.id == esc["pesos"].id


def test_u9_cuenta_por_defecto_nunca_es_un_apartado():
    """U9: la principal o la única que se elige sola tiene que ser de día a día."""
    apartado = SimpleNamespace(
        es_principal=True, tipo_cuenta=TipoCuenta.APARTADO, nombre="Reserva"
    )
    dia = SimpleNamespace(
        es_principal=False, tipo_cuenta=TipoCuenta.DIA_A_DIA, nombre="Disponible"
    )
    assert cuentas_wpp.cuenta_por_defecto([apartado, dia]) is dia
    assert cuentas_wpp.cuenta_por_defecto([apartado]) is None
    otra = SimpleNamespace(
        es_principal=False, tipo_cuenta=TipoCuenta.DIA_A_DIA, nombre="Otra"
    )
    assert cuentas_wpp.cuenta_por_defecto([apartado, dia, otra]) is None


def test_u10_menu_con_nombres_visibles_y_dia_a_dia_primero(db):
    """U10: el menú muestra 'Galicia · Pesos' y deja los apartados al final."""
    esc = _escenario(db)
    pool = _pool(db, esc, Moneda.ARS)
    tipos = [b.tipo_cuenta for b in pool]
    assert tipos[: tipos.count(TipoCuenta.DIA_A_DIA)] == [TipoCuenta.DIA_A_DIA] * tipos.count(
        TipoCuenta.DIA_A_DIA
    )
    menu = _generar_menu_billeteras(pool)
    assert menu.split("\n") == [
        "¿De qué cuenta salió?",
        "1. Galicia · Pesos",
        "2. Mercado Pago · Disponible",
        "3. Santander",
        "4. Galicia · Ahorro",
        "5. Mercado Pago · Vacaciones",
    ]


# ---------------------------------------------------------------------------
# VA: mensajes de punta a punta (IA reemplazada por respuestas fijas)
# ---------------------------------------------------------------------------


def _ia(monkeypatch, resp: dict) -> None:
    """Reemplaza la IA por una respuesta fija."""
    monkeypatch.setattr(ai_service, "procesar_mensaje", lambda *_a, **_kw: resp)


def test_va1_gasto_nombrando_la_billetera_va_a_su_cuenta_en_pesos(db, monkeypatch):
    """VA1: 'con galicia' anota en Galicia · Pesos y lo dice así."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(5000.0, "Supermercado", "Súper", billetera="Galicia"))
    _enviar(TEL, "gasté 5000 en el súper con galicia")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["pesos"].id
    assert enviados[-1] == "Listo, anoté $5.000 en Supermercado desde Galicia · Pesos."


def test_va2_gasto_en_dolares_va_a_la_cuenta_en_dolares(db, monkeypatch):
    """VA2: 20 dólares 'con galicia' salen de Galicia · Dólares."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    resp = _resp_grabacion(20.0, "Delivery", "Pedido", billetera="Galicia")
    resp["entidades"]["moneda"] = "USD"
    _ia(monkeypatch, resp)
    _enviar(TEL, "gasté 20 dólares en amazon con galicia")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["dolares"].id
    assert enviados[-1] == "Listo, anoté US$20 en Delivery desde Galicia · Dólares."


def test_va3_alias_de_la_billetera_va_al_disponible(db, monkeypatch):
    """VA3: 'con mp' anota en Mercado Pago · Disponible, no en la reserva."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(8000.0, "Delivery", "Pedido", billetera="Mercado Pago"))
    _enviar(TEL, "pedí delivery 8000 con mp")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["disponible"].id
    assert enviados[-1] == "Listo, anoté $8.000 en Delivery desde Mercado Pago · Disponible."


def test_va4_apartado_nombrado(db, monkeypatch):
    """VA4: si el mensaje nombra la reserva, sale de la reserva."""
    esc = _escenario(db)
    instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(30000.0, "Viajes", "Pasajes", billetera="Vacaciones"))
    _enviar(TEL, "pagué 30000 de pasajes con vacaciones")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["vacaciones"].id


def test_va5_sin_cuenta_nombrada_va_a_la_principal(db, monkeypatch):
    """VA5: sin cuenta nombrada va a la principal (Galicia · Pesos), nunca a Ahorro."""
    esc = _escenario(db)
    instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(2000.0, "Kiosco", "Kiosco"))
    _enviar(TEL, "gasté 2000 en el kiosco")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["pesos"].id


def test_va6_unica_cuenta_de_dia_a_dia_se_usa_sin_preguntar(db, monkeypatch):
    """VA6: con Disponible y una reserva (sin principal), va a Disponible sin preguntar."""
    _seed_catalogo(db)
    u = _usuario(db, "va6")
    disp = _cuenta(db, u, "Disponible", 0, entidad_id="mercadopago")
    _cuenta(
        db, u, "Auto", 1, entidad_id="mercadopago",
        tipo_cuenta=TipoCuenta.APARTADO, proposito_apartado=PropositoApartado.AHORRO,
    )
    _renombrar_contenedor(db, disp, "Mercado Pago")
    db.expire_all()
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(1500.0, "Kiosco", "Kiosco"))
    _enviar(TEL, "gasté 1500 en el kiosco")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == disp.id
    assert enviados[-1] == "Listo, anoté $1.500 en Kiosco desde Mercado Pago · Disponible."


def test_va7_plazo_fijo_nombrado_no_se_usa(db, monkeypatch):
    """VA7: 'con el plazo fijo' no anota nada y pide elegir otra cuenta."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(4000.0, "Kiosco", "Kiosco", billetera="Plazo fijo"))
    _enviar(TEL, "gasté 4000 en el kiosco con el plazo fijo")
    assert _ultima_tx(db) is None
    assert "Plazo fijo" not in enviados[-1]
    assert enviados[-1].startswith("No encontré esa cuenta. Elegí una:\n1. Galicia · Pesos")


def test_va8_la_palabra_pesos_no_cambia_la_cuenta(db, monkeypatch):
    """VA8: con Santander de principal, 'gasté 3000 pesos' va a Santander (no a Galicia · Pesos)."""
    esc = _escenario(db)
    pesos = db.get(Billetera, esc["pesos"].id)
    pesos.es_principal = False
    db.get(Billetera, esc["santander"].id).es_principal = True
    db.commit()
    instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_grabacion(3000.0, "Supermercado", "Súper"))
    _enviar(TEL, "gasté 3000 pesos en el súper")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["santander"].id


# ---------------------------------------------------------------------------
# VS: saldos por billetera y por cuenta
# ---------------------------------------------------------------------------


def test_vs1_saldo_de_una_billetera_con_cada_cuenta(db, monkeypatch):
    """VS1: '¿cuánto tengo en galicia?' muestra un renglón por cuenta."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_saldo("Galicia"))
    _enviar(TEL, "cuánto tengo en galicia")
    assert enviados[-1] == (
        "En Galicia tenés:\n"
        "- Pesos: $100.000\n"
        "- Dólares: US$1.200\n"
        "- Ahorro: $200.000 (apartado)\n"
        "- Plazo fijo: $500.000 (inversión)"
    )


def test_vs2_saldo_de_una_cuenta(db, monkeypatch):
    """VS2: '¿cuánto tengo en vacaciones?' muestra solo esa cuenta."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_saldo("Vacaciones"))
    _enviar(TEL, "cuánto tengo en vacaciones")
    assert enviados[-1] == "En Mercado Pago · Vacaciones tenés $150.000."


def test_vs3_saldo_de_cada_cuenta(db, monkeypatch):
    """VS3: '¿cuánto tengo en cada cuenta?' da un renglón por billetera, pesos y dólares aparte."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_saldo(None))
    _enviar(TEL, "cuánto tengo en cada cuenta")
    assert enviados[-1] == (
        "Esto tenés en cada cuenta:\n"
        "- Galicia: $800.000 y US$1.200\n"
        "- Mercado Pago: $470.000\n"
        "- Santander: $50.000"
    )


def test_vs4_cuanto_tengo_sigue_igual(db, monkeypatch):
    """VS4: '¿cuánto tengo?' sin cuenta nombrada sigue con el total de siempre."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _resp_saldo(None))
    _enviar(TEL, "cuánto tengo")
    assert enviados[-1].startswith("Tenés ")
    assert "en tus cuentas" in enviados[-1].split("\n")[0]


def test_vs5_textos_de_saldo_cumplen_las_reglas(db, monkeypatch):
    """VS5: los textos nuevos pasan las reglas de WhatsApp."""
    from app.core.reglas_texto_wpp import problemas_texto_wpp

    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    for billetera, texto in (
        ("Galicia", "cuánto tengo en galicia"),
        ("Vacaciones", "cuánto tengo en vacaciones"),
        (None, "cuánto tengo en cada cuenta"),
    ):
        _ia(monkeypatch, _resp_saldo(billetera))
        _enviar(TEL, texto)
        assert problemas_texto_wpp(enviados[-1]) == [], enviados[-1]


def test_va9_propuesta_muestra_la_cuenta_y_al_confirmar_anota_ahi(db, monkeypatch):
    """VA9: con duda, propone 'desde Galicia · Dólares' y al decir sí anota en esa cuenta."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    resp = _resp_grabacion(15.0, "Otros", "Algo", billetera="Galicia", confianza=0.5)
    resp["entidades"]["moneda"] = "USD"
    _ia(monkeypatch, resp)
    _enviar(TEL, "15 dólares con galicia")
    assert enviados[-1] == "¿Anoto US$15 en Otros desde Galicia · Dólares?"
    assert _ultima_tx(db) is None
    _ia(monkeypatch, {"intent": "confirmar", "entidades": {}, "confianza": 1.0})
    _enviar(TEL, "sí")
    tx = _ultima_tx(db)
    assert tx is not None and tx.billetera_id == esc["dolares"].id
    assert enviados[-1].endswith("desde Galicia · Dólares.")
