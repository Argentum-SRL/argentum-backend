# -*- coding: utf-8 -*-
"""
Pruebas de V4d: apartados, plazo fijo y metas con cuentas por WhatsApp.

3bA: "abrí una reserva para viaje en mercado pago con 20000" pregunta "¿Para qué es?"
(1. Para ahorrar / 2. Para gastos del mes) y crea el apartado con ese saldo.
7A: "hice un plazo fijo de 500000 en santander a 30 días al 30%" pregunta Sí o No y lo
crea; al vencer, "renové el plazo fijo" lo renueva con el total y "volvió a mi cuenta"
pasa el total a la cuenta de día a día de esa billetera.
14A: "uní la meta viaje con galicia ahorro" une la cuenta; el aporte a una meta con
cuentas es un pase; "mis metas" y la IA ven el avance.
5A en un lote y tasa sugerida sola (6A).
Escenario de V4a: Galicia (Pesos, Dólares, Ahorro y un plazo fijo), Mercado Pago
(Disponible y la reserva Vacaciones) y Santander. Hoy fijo: 19/11/2026. Sin IA real.
"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.contenedor import Contenedor
from app.models.conversacion_wpp import ConversacionWpp
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.movimiento_meta import MovimientoMeta
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.tasa_entidad import TasaEntidad
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda
from app.routers.whatsapp import plazo_fijo_wpp
from app.routers.whatsapp.apartado_wpp import TEXTO_APARTADO_FALTA_DATO, detectar_apartado
from app.routers.whatsapp.metas_cuentas_wpp import TEXTO_CUENTA_NO_ENCONTRADA, detectar_unir
from app.routers.whatsapp.plazo_fijo_wpp import (
    TEXTO_PF_FALTA_DATO,
    TEXTO_SIN_VENCIDOS,
    agregar_aviso_plazo_fijo,
    detectar_plazo_fijo,
)
from app.services import ai_service, tasas_service
from app.services.contexto_financiero_service import _resumen_metas_activas_sync
from app.services.wpp_interactivos import armar_interactivo
from app.services.whatsapp_service import buzon_de_respuesta
from app.utils.fecha import TZ_ARGENTINA
from tests.test_cuenta_inventada_m2d3 import _resp_grabacion
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _cuenta,
    _enviar,
    _escenario,
    _ia,
    _renombrar_contenedor,
    _entorno_seguro,
    db_fixture,
)
from tests.wpp_familias_helpers import instalar_enviados

_ = (_FIXTURES, _entorno_seguro, db_fixture)

HOY = date(2026, 11, 19)
NADA = {
    "intent": "desconocido",
    "entidades": {},
    "confianza": 1.0,
    "respuesta_usuario": "No te entendí.",
}


def _buscar(db: Session, nombre: str, contenedor_id=None) -> Billetera | None:
    """Cuenta por nombre (y billetera, si se pasa)."""
    db.expire_all()
    q = select(Billetera).where(Billetera.nombre == nombre)
    if contenedor_id is not None:
        q = q.where(Billetera.contenedor_id == contenedor_id)
    return db.execute(q).scalars().first()


def _cantidad(db: Session, modelo) -> int:
    """Cantidad de filas de una tabla."""
    return db.execute(select(func.count()).select_from(modelo)).scalar()


def _tasa(db: Session, clave: str, tna: str) -> None:
    """Tasa de catálogo de hoy para una clave."""
    db.add(
        TasaEntidad(
            fuente="argentinadatos_fci",
            clave=clave,
            tna=Decimal(tna),
            fecha_dato=HOY,
            fecha_consulta=datetime.combine(HOY, time(9, 0), tzinfo=TZ_ARGENTINA),
        )
    )
    db.commit()


def _pf_vencido(db: Session, esc: dict, nombre: str = "Plazo fijo vencido") -> Billetera:
    """Plazo fijo de Galicia de $100.000 al 30% que venció ayer (30 días)."""
    pf = _cuenta(
        db, esc["usuario"], nombre, 7, entidad_id="galicia", saldo=Decimal("100000"),
        tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True, tna=Decimal("30"),
        pf_monto=Decimal("100000"), pf_fecha_constitucion=date(2026, 10, 19),
        pf_fecha_vencimiento=date(2026, 11, 18),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
        contenedor_id=esc["pesos"].contenedor_id,
    )
    db.expire_all()
    return pf


def _meta(db: Session, esc: dict, nombre: str, objetivo: str, actual: str = "0") -> Meta:
    """Meta activa en pesos."""
    m = Meta(
        usuario_id=esc["usuario"].id,
        nombre=nombre,
        monto_objetivo=Decimal(objetivo),
        moneda=Moneda.ARS,
        monto_actual=Decimal(actual),
        estado=EstadoMeta.ACTIVA,
    )
    db.add(m)
    db.commit()
    return m


# ---------------------------------------------------------------------------
# DP: los detectores
# ---------------------------------------------------------------------------


def test_dp1_detecta_apartado():
    """DP1: nombre, dónde, cuánto y moneda del apartado."""
    casos = {
        "abrí una reserva para viaje en mercado pago con 20000": (
            "Viaje", "mercado pago", Decimal("20000"), "ARS",
        ),
        "creá un apartado en galicia con 100 mil": (None, "galicia", Decimal("100000"), "ARS"),
        "nuevo apartado Auto en dólares en galicia con 300": (
            "Auto", "galicia", Decimal("300"), "USD",
        ),
        "armé una reserva de 5000 en mp": (None, "mp", Decimal("5000"), "ARS"),
    }
    for texto, (nombre, donde, monto, moneda) in casos.items():
        p = detectar_apartado(texto)
        assert p is not None, texto
        assert (p["nombre"], p["donde"], p["monto"], p["moneda"]) == (
            nombre, donde, monto, moneda,
        ), texto
    assert detectar_apartado("abrí un apartado con 5000")["donde"] is None
    for texto in ("separé 20000 en una reserva", "abrí una cuenta en brubank con 5000"):
        assert detectar_apartado(texto) is None, texto


def test_dp2_detecta_plazo_fijo():
    """DP2: dónde, cuánto, días (o meses), tasa, moneda y UVA."""
    p = detectar_plazo_fijo("hice un plazo fijo de 500000 en santander a 30 días al 30%")
    assert p == {
        "donde": "santander", "monto": Decimal("500000"), "moneda": "ARS",
        "dias": 30, "tna": Decimal("30"), "uva": False,
    }
    p = detectar_plazo_fijo("puse 1000000 en plazo fijo en galicia a 2 meses tna 29,5")
    assert (p["donde"], p["monto"], p["dias"], p["tna"]) == (
        "galicia", Decimal("1000000"), 60, Decimal("29.5"),
    )
    p = detectar_plazo_fijo("armé un plazo fijo uva de 200000 en galicia a 90 dias al 1%")
    assert p["uva"] is True and p["dias"] == 90 and p["tna"] == Decimal("1")
    p = detectar_plazo_fijo("hice un plazo fijo de 1000 dolares en galicia a 30 dias al 1%")
    assert p["moneda"] == "USD" and p["monto"] == Decimal("1000") and p["donde"] == "galicia"
    sin_tasa = detectar_plazo_fijo("hice un plazo fijo de 500000 en galicia a 30 dias")
    assert sin_tasa["tna"] is None and sin_tasa["dias"] == 30


def test_dp3_no_son_altas_de_plazo_fijo():
    """DP3: pases, consultas y vencimientos no son altas."""
    for texto in (
        "pasé 1000 al plazo fijo",
        "cuánto tengo en el plazo fijo",
        "renové el plazo fijo",
        "venció mi plazo fijo",
        "volvió el plazo fijo a mi cuenta",
        "gasté 5000 en el kiosco",
    ):
        assert detectar_plazo_fijo(texto) is None, texto


def test_dp4_detecta_unir_meta():
    """DP4: la meta y la cuenta en los dos órdenes."""
    assert detectar_unir("uní la meta viaje con galicia ahorro") == {
        "meta": "viaje", "cuenta": "galicia ahorro",
    }
    assert detectar_unir("vinculá el apartado vacaciones a la meta de viaje") == {
        "meta": "viaje", "cuenta": "vacaciones",
    }
    assert detectar_unir("uní galicia con mercado pago") is None
    assert detectar_unir("aporté 5000 a la meta viaje") is None


# ---------------------------------------------------------------------------
# AP: apartados nuevos (3bA, 10A, 6A)
# ---------------------------------------------------------------------------


def test_ap1_reserva_para_ahorrar_con_tasa_sola(db, monkeypatch):
    """AP1: pregunta para qué es; con 1 crea el apartado para ahorrar con la tasa de MP."""
    esc = _escenario(db)
    _tasa(db, "Mercado Fondo - Clase A", "28.5")
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "abrí una reserva para viaje en mercado pago con 20000")
    assert enviados[-1] == (
        "Apartado Viaje en Mercado Pago con $20.000. ¿Para qué es?\n"
        "1. Para ahorrar\n2. Para gastos del mes"
    )
    assert _buscar(db, "Viaje") is None
    _enviar(TEL, "1")
    assert enviados[-1] == "Listo. Creé Mercado Pago · Viaje con $20.000 para ahorrar."
    b = _buscar(db, "Viaje")
    assert b.tipo_cuenta == TipoCuenta.APARTADO
    assert b.proposito_apartado == PropositoApartado.AHORRO
    assert b.saldo_actual == Decimal("20000") and b.fecha_saldo == HOY
    assert b.tiene_punto_partida is True and b.entidad_id == "mercadopago"
    assert b.contenedor_id == esc["disponible"].contenedor_id
    tasas = tasas_service.ultimas_tasas(db, ["Mercado Fondo - Clase A"])
    tasa = tasas_service.tasa_efectiva(b, tasas, b.saldo_actual, HOY)
    assert tasa.origen == "automatica" and tasa.tna == Decimal("28.5")


def test_ap2_para_gastos_del_mes_con_palabras(db, monkeypatch):
    """AP2: sin nombre y con 'para gastos del mes': se llama Gastos del mes."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "creá un apartado en galicia con 30000")
    assert enviados[-1].startswith("Apartado en Galicia con $30.000. ¿Para qué es?")
    _enviar(TEL, "para gastos del mes")
    assert enviados[-1] == "Listo. Creé Galicia · Gastos del mes con $30.000 para gastos del mes."
    b = _buscar(db, "Gastos del mes", esc["pesos"].contenedor_id)
    assert b.proposito_apartado == PropositoApartado.GASTOS_MES


def test_ap3_nombre_repetido_suma_un_numero(db, monkeypatch):
    """AP3: Galicia ya tiene Ahorro: el nuevo se llama Ahorro 2."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "abrí un apartado en galicia con 1000")
    _enviar(TEL, "ahorrar")
    assert enviados[-1] == "Listo. Creé Galicia · Ahorro 2 con $1.000 para ahorrar."
    assert _buscar(db, "Ahorro 2", esc["pesos"].contenedor_id) is not None


def test_ap4_falta_donde_o_cuanto(db, monkeypatch):
    """AP4: sin monto o sin dónde explica cómo mandarlo y no deja pregunta abierta."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad(db, Billetera)
    _enviar(TEL, "abrí un apartado en galicia")
    assert enviados[-1] == TEXTO_APARTADO_FALTA_DATO
    _enviar(TEL, "abrí un apartado con 5000")
    assert enviados[-1] == TEXTO_APARTADO_FALTA_DATO
    _enviar(TEL, "1")
    assert _cantidad(db, Billetera) == antes


def test_ap5_no_y_otro_mensaje(db, monkeypatch):
    """AP5: No no lo crea; otro mensaje cierra la pregunta y sigue su camino."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad(db, Billetera)
    _enviar(TEL, "abrí una reserva en mp con 5000")
    _enviar(TEL, "no")
    assert enviados[-1] == "Listo, no lo creo."
    _enviar(TEL, "abrí una reserva en mp con 5000")
    _enviar(TEL, "qué onda")
    assert enviados[-1] != "Listo, no lo creo."
    _enviar(TEL, "1")
    assert _cantidad(db, Billetera) == antes


def test_ap6_numero_fuera_de_la_lista_deja_la_pregunta(db, monkeypatch):
    """AP6: '3' avisa y la pregunta sigue; '2' la crea para gastos del mes."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "abrí un apartado super en santander con 8000")
    _enviar(TEL, "3")
    assert enviados[-1] == "Ese número no está en la lista. Elegí del 1 al 2."
    _enviar(TEL, "2")
    assert enviados[-1] == "Listo. Creé Santander · Super con $8.000 para gastos del mes."


def test_ap7_billetera_nueva_y_efectivo(db, monkeypatch):
    """AP7: Brubank no existe: crea la billetera con el apartado; en efectivo no se puede."""
    esc = _escenario(db)
    efectivo = _cuenta(db, esc["usuario"], "Efectivo", 8, es_efectivo=True)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "abrí un apartado en brubank con 7000")
    _enviar(TEL, "1")
    b = _buscar(db, "Ahorro", None)
    nuevo = [c for c in db.execute(select(Contenedor)).scalars() if c.nombre == "Brubank"]
    assert len(nuevo) == 1 and nuevo[0].entidad_id == "brubank"
    assert enviados[-1] == "Listo. Creé Ahorro con $7.000 para ahorrar."
    assert b is not None
    antes = _cantidad(db, Billetera)
    _enviar(TEL, "abrí un apartado en efectivo con 1000")
    assert enviados[-1] == "El efectivo solo puede ser una cuenta del día a día."
    assert _cantidad(db, Billetera) == antes
    assert efectivo.contenedor_id is not None


def test_ap8_botones_y_reglas_de_texto():
    """AP8: '¿Para qué es?' sale con dos botones; los textos cumplen las reglas."""
    pregunta = (
        "Apartado Viaje en Mercado Pago con $20.000. ¿Para qué es?\n"
        "1. Para ahorrar\n2. Para gastos del mes"
    )
    bloque = armar_interactivo(pregunta)
    titulos = [b["reply"]["title"] for b in bloque["action"]["buttons"]]
    assert bloque["type"] == "button" and titulos == ["Para ahorrar", "Para gastos del mes"]
    for texto in (
        pregunta,
        TEXTO_APARTADO_FALTA_DATO,
        "Listo. Creé Mercado Pago · Viaje con $20.000 para ahorrar.",
        TEXTO_PF_FALTA_DATO,
        "¿Creo el plazo fijo en Santander de $500.000 a 30 días al 30%?",
        "Listo. Creé Santander · Plazo fijo con $500.000.\nVas a cobrar $512.329 el 19/12.",
        "Venció tu plazo fijo de Galicia. ¿Lo renovaste o volvió a tu cuenta?",
        "Venció Galicia · Plazo fijo vencido. ¿Lo renovaste o volvió a tu cuenta?\n"
        "1. Lo renové\n2. Volvió a mi cuenta",
        "Listo. Lo renové con $102.466 hasta el 18/12.",
        "Listo. Pasé $102.466 a Galicia · Pesos.",
        TEXTO_SIN_VENCIDOS,
        "¿La plata que ya juntaste para Viaje está en Galicia · Ahorro?",
        "Listo. Uní Galicia · Ahorro a tu meta Viaje.",
        TEXTO_CUENTA_NO_ENCONTRADA,
    ):
        assert problemas_texto_wpp(texto) == [], texto
    si_no = armar_interactivo("¿Creo el plazo fijo en Santander de $500.000 a 30 días al 30%?")
    assert [b["reply"]["title"] for b in si_no["action"]["buttons"]] == ["Sí", "No"]
    unir = armar_interactivo("¿La plata que ya juntaste para Viaje está en Galicia · Ahorro?")
    assert [b["reply"]["title"] for b in unir["action"]["buttons"]] == ["Sí", "No"]
    vencido = armar_interactivo(
        "Venció Galicia · Plazo fijo. ¿Lo renovaste o volvió a tu cuenta?\n"
        "1. Lo renové\n2. Volvió a mi cuenta"
    )
    titulos = [b["reply"]["title"] for b in vencido["action"]["buttons"]]
    assert titulos == ["Lo renové", "Volvió a mi cuenta"]


# ---------------------------------------------------------------------------
# PF: plazo fijo nuevo (7A, 10A)
# ---------------------------------------------------------------------------


def test_pf1_plazo_fijo_nuevo_y_cuanto_va_a_cobrar(db, monkeypatch):
    """PF1: pregunta Sí o No; con Sí lo crea y dice cuánto va a cobrar."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "hice un plazo fijo de 500000 en santander a 30 días al 30%")
    assert enviados[-1] == "¿Creo el plazo fijo en Santander de $500.000 a 30 días al 30%?"
    assert _buscar(db, "Plazo fijo", esc["santander"].contenedor_id) is None
    _enviar(TEL, "sí")
    assert enviados[-1] == (
        "Listo. Creé Santander · Plazo fijo con $500.000.\nVas a cobrar $512.329 el 19/12."
    )
    pf = _buscar(db, "Plazo fijo", esc["santander"].contenedor_id)
    assert pf.tipo_cuenta == TipoCuenta.INVERSION and pf.es_inversion is True
    assert pf.pf_monto == Decimal("500000") and pf.tna == Decimal("30")
    assert pf.pf_fecha_constitucion == HOY and pf.pf_fecha_vencimiento == date(2026, 12, 19)
    assert pf.pf_modalidad == ModalidadPlazoFijo.TRADICIONAL
    assert pf.saldo_actual == Decimal("500000") and pf.fecha_saldo == HOY
    tasa = tasas_service.tasa_efectiva(pf, {}, pf.saldo_actual, HOY)
    assert tasa.origen == "plazo_fijo" and tasa.tna == Decimal("30")


def test_pf2_segundo_plazo_fijo_en_meses_y_tasa_con_coma(db, monkeypatch):
    """PF2: Galicia ya tiene uno: el nuevo se llama Plazo fijo 2; 2 meses son 60 días."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "puse 1000000 en plazo fijo en galicia a 2 meses tna 29,5")
    assert enviados[-1] == "¿Creo el plazo fijo en Galicia de $1.000.000 a 60 días al 29,5%?"
    _enviar(TEL, "si")
    pf = _buscar(db, "Plazo fijo 2", esc["pesos"].contenedor_id)
    assert pf is not None and pf.pf_fecha_vencimiento == date(2027, 1, 18)
    assert enviados[-1].startswith("Listo. Creé Galicia · Plazo fijo 2 con $1.000.000.")


def test_pf3_falta_un_dato(db, monkeypatch):
    """PF3: sin tasa (no hay tasa de catálogo para plazo fijo) explica cómo mandarlo."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad(db, Billetera)
    _enviar(TEL, "hice un plazo fijo de 500000 en galicia a 30 dias")
    assert enviados[-1] == TEXTO_PF_FALTA_DATO
    _enviar(TEL, "sí")
    assert _cantidad(db, Billetera) == antes


def test_pf4_uva_en_dolares_no_y_uva_en_pesos(db, monkeypatch):
    """PF4: UVA en dólares no se puede; UVA en pesos se crea (sin dato de inflación)."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "hice un plazo fijo uva de 1000 dolares en galicia a 90 dias al 1%")
    assert enviados[-1] == "El plazo fijo UVA es solo en pesos."
    _enviar(TEL, "armé un plazo fijo uva de 200000 en galicia a 90 dias al 1%")
    assert enviados[-1] == "¿Creo el plazo fijo UVA en Galicia de $200.000 a 90 días al 1%?"
    _enviar(TEL, "dale")
    pf = _buscar(db, "Plazo fijo 2", esc["pesos"].contenedor_id)
    assert pf.pf_modalidad == ModalidadPlazoFijo.UVA
    assert enviados[-1] == "Listo. Creé Galicia · Plazo fijo 2 con $200.000."


def test_pf5_no_no_lo_crea(db, monkeypatch):
    """PF5: con No no crea nada."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    antes = _cantidad(db, Billetera)
    _enviar(TEL, "hice un plazo fijo de 500000 en santander a 30 dias al 30%")
    _enviar(TEL, "no")
    assert enviados[-1] == "Listo, no lo creo."
    assert _cantidad(db, Billetera) == antes


def test_pf6_plazo_fijo_en_billetera_nueva(db, monkeypatch):
    """PF6: Brubank no existe: crea la billetera Brubank con el plazo fijo en dólares."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "hice un plazo fijo de 1000 dolares en brubank a 30 dias al 1%")
    assert enviados[-1] == "¿Creo el plazo fijo en Brubank de US$1.000 a 30 días al 1%?"
    _enviar(TEL, "sí")
    pf = _buscar(db, "Plazo fijo")
    pfs = [
        b for b in db.execute(select(Billetera)).scalars()
        if b.entidad_id == "brubank"
    ]
    assert len(pfs) == 1 and pfs[0].moneda == Moneda.USD
    assert db.get(Contenedor, pfs[0].contenedor_id).nombre == "Brubank"
    assert pf is not None
    assert enviados[-1] == "Listo. Creé Plazo fijo con US$1.000.\nVas a cobrar US$1.001 el 19/12."


# ---------------------------------------------------------------------------
# VE: plazo fijo vencido (7A)
# ---------------------------------------------------------------------------


def test_ve1_renovar_con_el_total(db, monkeypatch):
    """VE1: 'renové el plazo fijo' cobra el interés y sigue 30 días más con el total."""
    esc = _escenario(db)
    pf = _pf_vencido(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "renové el plazo fijo")
    assert enviados[-1] == "Listo. Lo renové con $102.466 hasta el 18/12."
    db.expire_all()
    pf = db.get(Billetera, pf.id)
    assert pf.pf_monto == Decimal("102465.75") and pf.saldo_actual == Decimal("102465.75")
    assert pf.pf_fecha_constitucion == date(2026, 11, 18)
    assert pf.pf_fecha_vencimiento == date(2026, 12, 18)
    assert pf.estado == EstadoBilletera.ACTIVA and pf.tna == Decimal("30")
    rend = db.execute(select(RendimientoBilletera)).scalars().all()
    assert len(rend) == 1 and rend[0].monto == Decimal("2465.75")


def test_ve2_volvio_a_la_cuenta(db, monkeypatch):
    """VE2: 'volvió a mi cuenta' pasa el total a Galicia · Pesos y archiva el plazo fijo."""
    esc = _escenario(db)
    pf = _pf_vencido(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "el plazo fijo volvió a mi cuenta")
    assert enviados[-1] == "Listo. Pasé $102.466 a Galicia · Pesos."
    db.expire_all()
    pf = db.get(Billetera, pf.id)
    pesos = db.get(Billetera, esc["pesos"].id)
    assert pf.estado == EstadoBilletera.ARCHIVADA and pf.saldo_actual == Decimal("0")
    assert pesos.saldo_actual == Decimal("100000") + Decimal("102465.75")
    tr = db.execute(select(TransferenciaInterna)).scalars().one()
    assert tr.billetera_origen_id == pf.id and tr.billetera_destino_id == pesos.id
    assert _cantidad(db, Transaccion) == 0


def test_ve3_vencio_pregunta_y_responde_con_numero(db, monkeypatch):
    """VE3: 'venció mi plazo fijo' pregunta con dos opciones; '2' lo pasa a la cuenta."""
    esc = _escenario(db)
    pf = _pf_vencido(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "venció mi plazo fijo")
    assert enviados[-1] == (
        "Venció Galicia · Plazo fijo vencido. ¿Lo renovaste o volvió a tu cuenta?\n"
        "1. Lo renové\n2. Volvió a mi cuenta"
    )
    _enviar(TEL, "2")
    assert enviados[-1] == "Listo. Pasé $102.466 a Galicia · Pesos."
    db.expire_all()
    assert db.get(Billetera, pf.id).estado == EstadoBilletera.ARCHIVADA


def test_ve4_renovar_con_otros_dias_y_tasa(db, monkeypatch):
    """VE4: 'a 60 días al 28%' cambia el plazo y la tasa de la renovación."""
    esc = _escenario(db)
    pf = _pf_vencido(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "renové el plazo fijo a 60 días al 28%")
    assert enviados[-1] == "Listo. Lo renové con $102.466 hasta el 17/01."
    db.expire_all()
    pf = db.get(Billetera, pf.id)
    assert pf.tna == Decimal("28") and pf.pf_fecha_vencimiento == date(2027, 1, 17)


def test_ve5_sin_vencidos(db, monkeypatch):
    """VE5: el plazo fijo de Galicia vence el 10/12: no hay nada vencido."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "renové el plazo fijo")
    assert enviados[-1] == TEXTO_SIN_VENCIDOS
    assert _cantidad(db, RendimientoBilletera) == 0


def test_ve6_aviso_una_vez_cada_3_dias_y_respuesta(db, monkeypatch):
    """VE6: el aviso de un plazo fijo no se repite en 3 días; la respuesta lo resuelve."""
    esc = _escenario(db)
    _pf_vencido(db, esc)
    pf_b = _cuenta(
        db, esc["usuario"], "Plazo fijo", 9, entidad_id="santander", saldo=Decimal("100000"),
        tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True, tna=Decimal("30"),
        pf_monto=Decimal("100000"), pf_fecha_constitucion=date(2026, 10, 20),
        pf_fecha_vencimiento=HOY, pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
        contenedor_id=esc["santander"].contenedor_id,
    )
    u = esc["usuario"]
    with buzon_de_respuesta(TEL) as buzon:
        assert agregar_aviso_plazo_fijo(db, u) is True
        assert buzon._aviso_texto == (
            "Venció tu plazo fijo de Galicia. ¿Lo renovaste o volvió a tu cuenta?"
        )
    with buzon_de_respuesta(TEL) as buzon:
        assert agregar_aviso_plazo_fijo(db, u) is True
        assert buzon._aviso_texto == (
            "Venció tu plazo fijo de Santander. ¿Lo renovaste o volvió a tu cuenta?"
        )
        buzon._aviso_al_enviar()
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "volvió a mi cuenta")
    assert enviados[-1] == "Listo. Pasé $102.466 a Santander."
    db.expire_all()
    assert db.get(Billetera, pf_b.id).estado == EstadoBilletera.ARCHIVADA
    with buzon_de_respuesta(TEL):
        assert agregar_aviso_plazo_fijo(db, u) is False


def test_ve7_volvio_con_monto_dicho(db, monkeypatch):
    """VE7: si dice cuánto volvió y es más que lo calculado, usa ese total."""
    esc = _escenario(db)
    _pf_vencido(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "volvió el plazo fijo con 103000")
    assert enviados[-1] == "Listo. Pasé $103.000 a Galicia · Pesos."
    rend = db.execute(select(RendimientoBilletera)).scalars().one()
    assert rend.monto == Decimal("3000")


def test_ve8_sin_cuenta_de_dia_a_dia_la_crea_y_separa_la_meta(db, monkeypatch):
    """VE8: plazo fijo solo en Brubank y unido a una meta: crea Brubank · Pesos y lo separa."""
    esc = _escenario(db)
    pf = _cuenta(
        db, esc["usuario"], "Plazo fijo", 9, entidad_id="brubank", saldo=Decimal("100000"),
        tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True, tna=Decimal("30"),
        pf_monto=Decimal("100000"), pf_fecha_constitucion=date(2026, 10, 19),
        pf_fecha_vencimiento=date(2026, 11, 18),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    _renombrar_contenedor(db, pf, "Brubank")
    meta = _meta(db, esc, "Casa", "1000000")
    db.add(MetaCuenta(meta_id=meta.id, billetera_id=pf.id))
    db.commit()
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "volvió el plazo fijo de brubank")
    assert enviados[-1] == "Listo. Pasé $102.466 a Brubank · Pesos."
    nueva = _buscar(db, "Pesos", pf.contenedor_id)
    assert nueva.saldo_actual == Decimal("102465.75")
    assert nueva.tipo_cuenta == TipoCuenta.DIA_A_DIA
    assert _cantidad(db, MetaCuenta) == 0


# ---------------------------------------------------------------------------
# ME: metas con cuentas (4A, 14A)
# ---------------------------------------------------------------------------


def test_me1_unir_sin_aportes_de_antes(db, monkeypatch):
    """ME1: une Galicia · Ahorro a la meta Viaje sin preguntar."""
    esc = _escenario(db)
    meta = _meta(db, esc, "Viaje", "300000")
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "uní la meta viaje con galicia ahorro")
    assert enviados[-1] == "Listo. Uní Galicia · Ahorro a tu meta Viaje."
    mc = db.execute(select(MetaCuenta)).scalars().one()
    assert mc.meta_id == meta.id and mc.billetera_id == esc["ahorro"].id


def test_me2_unir_con_aportes_de_antes(db, monkeypatch):
    """ME2: pregunta si la plata de antes está en la cuenta; con Sí la acomoda una sola vez."""
    esc = _escenario(db)
    meta = _meta(db, esc, "Viaje", "300000", actual="50000")
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "uní el apartado ahorro a la meta viaje")
    assert enviados[-1] == "¿La plata que ya juntaste para Viaje está en Galicia · Ahorro?"
    assert _cantidad(db, MetaCuenta) == 0
    _enviar(TEL, "sí")
    assert enviados[-1] == "Listo. Uní Galicia · Ahorro a tu meta Viaje."
    db.expire_all()
    meta = db.get(Meta, meta.id)
    assert meta.aportes_en_cuentas == Decimal("50000")
    assert _resumen_metas_activas_sync(db, esc["usuario"].id)[0]["acumulado"] == 200000.0


def test_me3_unir_con_no_suma_lo_de_antes(db, monkeypatch):
    """ME3: con No, lo aportado antes sigue aparte y el avance lo suma."""
    esc = _escenario(db)
    _meta(db, esc, "Viaje", "300000", actual="50000")
    instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "uní la meta viaje con galicia ahorro")
    _enviar(TEL, "no")
    assert _cantidad(db, MetaCuenta) == 1
    assert _resumen_metas_activas_sync(db, esc["usuario"].id)[0]["acumulado"] == 250000.0


def test_me4_cuenta_que_no_se_puede_unir_o_no_existe(db, monkeypatch):
    """ME4: una cuenta de día a día no se une; una cuenta o meta que no existe lo dice."""
    esc = _escenario(db)
    _meta(db, esc, "Viaje", "300000")
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "uní la meta viaje con santander")
    assert enviados[-1] == (
        "Solo se puede unir un apartado para ahorrar o una cuenta de inversión."
    )
    _enviar(TEL, "uní la meta viaje con brubank")
    assert enviados[-1] == TEXTO_CUENTA_NO_ENCONTRADA
    _enviar(TEL, "uní la meta auto con galicia ahorro")
    assert enviados[-1] == "No encontré la meta auto. Preguntame _mis metas_ para verlas."
    assert _cantidad(db, MetaCuenta) == 0


def _unida(db: Session, esc: dict, objetivo: str) -> Meta:
    """Meta Viaje unida a Galicia · Ahorro ($200.000)."""
    meta = _meta(db, esc, "Viaje", objetivo)
    db.add(MetaCuenta(meta_id=meta.id, billetera_id=esc["ahorro"].id))
    db.commit()
    return meta


def test_me5_aporte_a_meta_con_cuentas_es_un_pase(db, monkeypatch):
    """ME5: el aporte pasa plata de Galicia · Pesos a Galicia · Ahorro; no es un gasto."""
    esc = _escenario(db)
    _unida(db, esc, "300000")
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "aporté 10000 a la meta viaje")
    assert enviados[-1] == "¿Aporto $10.000 a tu meta Viaje desde Pesos?"
    _enviar(TEL, "sí")
    assert enviados[-1] == "Listo, aporté $10.000 a tu meta Viaje."
    db.expire_all()
    assert db.get(Billetera, esc["pesos"].id).saldo_actual == Decimal("90000")
    assert db.get(Billetera, esc["ahorro"].id).saldo_actual == Decimal("210000")
    assert _cantidad(db, MovimientoMeta) == 0 and _cantidad(db, Transaccion) == 0
    tr = db.execute(select(TransferenciaInterna)).scalars().one()
    accion = db.execute(
        select(ConversacionWpp.accion_ejecutada).where(
            ConversacionWpp.accion_ejecutada.like("transferencia:%")
        )
    ).scalars().first()
    assert accion == f"transferencia:{tr.id}"


def test_me6_aporte_que_completa_la_meta(db, monkeypatch):
    """ME6: con el pase la meta llega al objetivo y queda completa."""
    esc = _escenario(db)
    meta = _unida(db, esc, "205000")
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "aporté 10000 a la meta viaje")
    _enviar(TEL, "sí")
    assert enviados[-1] == "Listo, aporté $10.000 a Viaje. ¡Completaste tu meta!"
    db.expire_all()
    assert db.get(Meta, meta.id).estado == EstadoMeta.COMPLETADA


def test_me7_mis_metas_muestra_el_avance(db, monkeypatch):
    """ME7: 'mis metas' muestra lo que hay en las cuentas de la meta."""
    esc = _escenario(db)
    _unida(db, esc, "400000")
    enviados = instalar_enviados(monkeypatch)
    resp = dict(NADA, intent="consultar_meta")
    _ia(monkeypatch, resp)
    _enviar(TEL, "mis metas")
    assert enviados[-1] == "Tus metas:\n- Viaje: $200.000 de $400.000 (50%)"


def test_me8_contexto_de_la_ia_con_el_avance_y_sin_cambios_sin_cuentas(db):
    """ME8: la IA ve el avance; una meta sin cuentas da lo mismo que antes."""
    esc = _escenario(db)
    _unida(db, esc, "400000")
    _meta(db, esc, "Auto", "900000", actual="123456.78")
    resumen = {f["nombre"]: f for f in _resumen_metas_activas_sync(db, esc["usuario"].id)}
    assert resumen["Viaje"]["acumulado"] == 200000.0
    assert resumen["Auto"] == {
        "nombre": "Auto", "objetivo": 900000.0, "acumulado": 123456.78, "moneda": "ARS",
    }
    ctx = ai_service._construir_contexto_financiero_uncached(esc["usuario"], db)
    metas_ia = {f["nombre"]: f["acumulado"] for f in ctx["metas_activas"]}
    assert metas_ia == {"Viaje": 200000.0, "Auto": 123456.78}


# ---------------------------------------------------------------------------
# LO: 5A dentro de un lote
# ---------------------------------------------------------------------------


def _lote(billetera: str) -> dict:
    """Dos gastos en un mensaje: el primero nombra una billetera."""
    return _resp_grabacion(
        5000.0, "Supermercado", "super", billetera=billetera, billetera_origen=billetera,
        adicionales=[
            {
                "monto": 3000.0, "moneda": "ARS", "tipo": "egreso",
                "categoria": "Kiosco", "descripcion": "kiosco",
            }
        ],
    )


def test_lo1_lote_con_entidad_sin_cargar_crearla(db, monkeypatch):
    """LO1: 'con brubank' en un lote pregunta Crearla; con 1 la crea y sigue el lote."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _lote("brubank"))
    _enviar(TEL, "gasté 5000 en el super con brubank y 3000 en el kiosco")
    assert enviados[-1] == "No tenés Brubank cargada.\n1. Crearla\n2. Era otra de tus cuentas"
    _ia(monkeypatch, NADA)
    _enviar(TEL, "1")
    assert enviados[-1] == (
        "Listo, anoté 2 gastos:\n- $5.000 en Supermercado · Brubank\n"
        "- $3.000 en Kiosco · Galicia · Pesos\nBrubank quedó en negativo."
    )
    brubank = _buscar(db, "Brubank")
    assert brubank is not None and brubank.tipo_cuenta == TipoCuenta.DIA_A_DIA
    assert brubank.saldo_actual == Decimal("-5000")
    txs = {t.billetera_id: t.monto for t in db.execute(select(Transaccion)).scalars()}
    assert txs == {brubank.id: Decimal("5000"), esc["pesos"].id: Decimal("3000")}


def test_lo2_lote_era_otra_muestra_el_menu(db, monkeypatch):
    """LO2: con 2 muestra el menú de cuentas en pesos y no crea nada."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _lote("brubank"))
    antes = _cantidad(db, Billetera)
    _enviar(TEL, "gasté 5000 en el super con brubank y 3000 en el kiosco")
    _ia(monkeypatch, NADA)
    _enviar(TEL, "2")
    assert "1. Galicia · Pesos" in enviados[-1]
    assert _cantidad(db, Billetera) == antes


def test_lo3_lote_con_la_billetera_que_existe_no_pregunta(db, monkeypatch):
    """LO3: un lote que nombra Santander (que existe) no pregunta Crearla."""
    _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, _lote("santander"))
    _enviar(TEL, "gasté 5000 en el super con santander y 3000 en el kiosco")
    assert "Crearla" not in enviados[-1]
