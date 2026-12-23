# -*- coding: utf-8 -*-
"""
Pruebas de V6 (decisiones 1A, 2A, 3A y 4A del 10/12/2026).

AV: los cuatro avisos de cada cuenta (16A), funciones puras y textos exactos.
AD: avisos con base sobre el escenario de V4a y el aviso del mes de la campana.
PW: plazo fijo vencido en la web (listar, renovar con la tasa de hoy, volver a la cuenta).
PM: plazo fijo de una meta (4A) en la web y por WhatsApp.
MA: meta completa por el saldo de sus cuentas (aviso una sola vez).
N7: el aviso de cuota sin tarjeta dice de qué cuenta sale.
Escenario de V4a: Galicia (Pesos, Dólares, Ahorro y un plazo fijo), Mercado Pago
(Disponible y la reserva Vacaciones) y Santander. Hoy fijo: 19/11/2026. Sin IA real.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.reglas_texto_web import problemas_texto_web
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.main import app
from app.models.billetera import Billetera, EstadoBilletera, ModalidadPlazoFijo, TipoCuenta
from app.models.categoria import Categoria
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.subcategoria import Subcategoria
from app.models.tasa_entidad import TasaEntidad
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.routers import plazos_fijos
from app.services import (
    avisos_cuentas_service as av,
    avisos_diarios_v6,
    metas_cuentas_service,
    plazo_fijo_vencimiento_service as pfv,
)
from app.services.avisos_cuentas_service import AvisoCuenta
from app.services.textos_avisos_web import texto_cuota_sin_tarjeta_vence
from app.utils.fecha import TZ_ARGENTINA
from tests.test_vc4a_wpp_cuentas import (
    TEL,
    _FIXTURES,
    _cuenta,
    _enviar,
    _escenario,
    _ia,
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
TEXTO_BCRA = "La caja de ahorro en pesos es gratis por norma del Banco Central: pedila en tu banco."


@pytest.fixture
def cliente(db, monkeypatch):
    """TestClient con la base de la prueba, el usuario del escenario y hoy fijo."""
    estado = {}
    monkeypatch.setattr(plazos_fijos, "hoy_argentina", lambda: HOY)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: estado["usuario"]
    try:
        yield TestClient(app), estado
    finally:
        app.dependency_overrides.clear()


def _tasa(db: Session, clave: str, tna: str, tope: str | None = None, fuente: str = "argentinadatos_fci") -> None:
    db.add(
        TasaEntidad(
            fuente=fuente,
            clave=clave,
            tna=Decimal(tna),
            tope=Decimal(tope) if tope else None,
            fecha_dato=HOY,
            fecha_consulta=datetime.combine(HOY, time(9, 0), tzinfo=TZ_ARGENTINA),
        )
    )
    db.commit()


def _comision(db: Session, cuenta: Billetera, fecha: date, monto: str = "8500") -> None:
    """Gasto confirmado en Banco > Comisiones que sale de la cuenta."""
    cat = db.execute(select(Categoria).where(Categoria.nombre == "Banco")).scalars().first()
    sub = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == cat.id, Subcategoria.nombre == "Comisiones"
        )
    ).scalars().first()
    db.add(
        Transaccion(
            id=uuid.uuid4(),
            usuario_id=cuenta.usuario_id,
            billetera_id=cuenta.id,
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal(monto),
            moneda=Moneda.ARS,
            fecha=fecha,
            descripcion="Mantenimiento",
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            metodo_pago=MetodoPago.DEBITO,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        )
    )
    db.commit()


def _pf_vencido(db: Session, esc: dict, contenedor_de: str = "pesos") -> Billetera:
    """Plazo fijo de Galicia de $100.000 al 30% que venció ayer (30 días)."""
    pf = _cuenta(
        db, esc["usuario"], "Plazo fijo vencido", 7, entidad_id="galicia",
        saldo=Decimal("100000"), tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True,
        tna=Decimal("30"), pf_monto=Decimal("100000"),
        pf_fecha_constitucion=date(2026, 10, 19), pf_fecha_vencimiento=date(2026, 11, 18),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
        contenedor_id=esc[contenedor_de].contenedor_id,
    )
    db.expire_all()
    return pf


def _meta(db: Session, esc: dict, nombre: str, objetivo: str) -> Meta:
    m = Meta(
        usuario_id=esc["usuario"].id,
        nombre=nombre,
        monto_objetivo=Decimal(objetivo),
        monto_actual=Decimal("0"),
        moneda=Moneda.ARS,
        estado=EstadoMeta.ACTIVA,
    )
    db.add(m)
    db.commit()
    return m


def _detalle(r) -> str:
    """Texto del error que devuelve la API (formato del proyecto)."""
    datos = r.json()
    return datos.get("detail") or datos["error"]["message"]


def _avisos(db: Session, esc: dict, monkeypatch, gasto: str | None = "60000", inf: str = "2.3"):
    monkeypatch.setattr(
        av, "gasto_de_un_mes", lambda *_a, **_k: Decimal(gasto) if gasto else None
    )
    db.expire_all()
    return av.avisos_de_usuario(db, esc["usuario"], HOY, inflacion_mes=lambda: Decimal(inf))


# ---------------------------------------------------------------------------
# AV: funciones puras y textos (2A)
# ---------------------------------------------------------------------------


def test_av1_no_rinde():
    """AV1: apartado por todo el saldo; día a día solo lo que pasa del gasto de un mes."""
    assert av.plata_que_no_rinde(Decimal("200000"), True, None) == Decimal("200000")
    assert av.plata_que_no_rinde(Decimal("900000"), False, Decimal("600000")) == Decimal("300000")
    assert av.plata_que_no_rinde(Decimal("500000"), False, Decimal("600000")) == Decimal("0")
    assert av.plata_que_no_rinde(Decimal("900000"), False, None) == Decimal("0")
    assert av.plata_que_no_rinde(Decimal("-10"), True, None) == Decimal("0")
    txt = av.texto_no_rinde(Decimal("300000"))
    assert txt == "$300.000 de esta cuenta no rinden nada."
    assert problemas_texto_web(txt) == []


def test_av2_tope_desde_el_uno_por_ciento():
    """AV2: el aviso del tope sale desde el 1% del tope."""
    tope = Decimal("1000000")
    assert av.exceso_tope(Decimal("1009999"), tope) == Decimal("0")
    assert av.exceso_tope(Decimal("1010000"), tope) == Decimal("10000")
    assert av.exceso_tope(Decimal("1200000"), None) == Decimal("0")
    txt = av.texto_tope(Decimal("200000"), tope, "ARS")
    assert txt == "$200.000 están por encima del tope de $1.000.000 y no rinden."
    assert problemas_texto_web(txt) == []


def test_av3_inflacion():
    """AV3: 22,8% por año (1,9% por mes) contra 2,3% esperado; la base es hasta el tope."""
    rinde, perdida = av.perdida_inflacion(
        Decimal("1000000"), None, Decimal("22.8"), Decimal("2.3")
    )
    assert rinde == Decimal("1.9") and perdida == Decimal("4000")
    txt = av.texto_inflacion(rinde, Decimal("2.3"), perdida)
    assert txt == "Rinde 1,9% por mes y la inflación esperada es 2,3%: pierde unos $4.000 por mes."
    assert problemas_texto_web(txt) == []
    _, con_tope = av.perdida_inflacion(
        Decimal("1000000"), Decimal("500000"), Decimal("22.8"), Decimal("2.3")
    )
    assert con_tope == Decimal("2000")
    assert av.perdida_inflacion(Decimal("1000000"), None, Decimal("30"), Decimal("2.3")) is None
    assert av.perdida_inflacion(Decimal("1000000"), None, Decimal("22.8"), None) is None
    assert av.perdida_inflacion(Decimal("100"), None, Decimal("22.8"), Decimal("2.3")) is None


def test_av4_mantenimiento():
    """AV4: comisiones en 2 de los 3 meses; el promedio es por mes con cobro."""
    assert av.costo_mantenimiento([Decimal("8500"), Decimal("0"), Decimal("8500")]) == Decimal("8500")
    assert av.costo_mantenimiento([Decimal("8500"), Decimal("0"), Decimal("0")]) is None
    assert av.costo_mantenimiento(
        [Decimal("9000"), Decimal("8000"), Decimal("0")]
    ) == Decimal("8500")
    txt = av.texto_mantenimiento(Decimal("8500"))
    assert txt == f"Te cobra unos $8.500 por mes de comisiones ($102.000 al año).\n{TEXTO_BCRA}"
    assert problemas_texto_web(txt) == []


def test_av5_campana_elige_el_de_mas_plata_y_textos():
    """AV5: la campana elige el aviso con más plata (primero pesos); textos exactos N19."""
    a = AvisoCuenta(uuid.uuid4(), "no_rinde", "x", Decimal("300000"), "ARS", ("$300.000",))
    b = AvisoCuenta(uuid.uuid4(), "mantenimiento", "y", Decimal("102000"), "ARS")
    c = AvisoCuenta(uuid.uuid4(), "tope", "z", Decimal("900000"), "USD")
    assert av.elegir_para_campana([b, a, c]) is a
    assert av.elegir_para_campana([]) is None
    textos = [
        av.texto_campana(a, "Galicia · Ahorro"),
        av.texto_campana(
            AvisoCuenta(a.billetera_id, "tope", "", Decimal("200000"), "ARS", ("$200.000",)),
            "Ualá",
        ),
        av.texto_campana(
            AvisoCuenta(
                a.billetera_id, "inflacion", "", Decimal("1"), "ARS",
                av.piezas_inflacion(Decimal("1.9"), Decimal("2.3"), Decimal("4000")),
            ),
            "Mercado Pago · Disponible",
        ),
        av.texto_campana(
            AvisoCuenta(
                a.billetera_id, "mantenimiento", "", Decimal("1"), "ARS", ("$8.500", "$102.000")
            ),
            "Santander",
        ),
    ]
    assert textos == [
        "$300.000 de Galicia · Ahorro no rinden nada.",
        "$200.000 de Ualá están por encima del tope y no rinden.",
        "Mercado Pago · Disponible rinde menos que la inflación.\n"
        "Rinde 1,9% por mes y la inflación esperada es 2,3%: pierde unos $4.000 por mes.",
        "Santander te cobra comisiones todos los meses.\n"
        f"Te cobra unos $8.500 por mes de comisiones ($102.000 al año).\n{TEXTO_BCRA}",
    ]
    for t in textos:
        assert problemas_texto_web(t) == []


def test_av6_redondeo():
    """AV6: pesos a 100 por debajo de 100.000 y a 1.000 desde ahí; dólares al entero."""
    assert av.redondear(Decimal("1280")) == Decimal("1300")
    assert av.redondear(Decimal("149499")) == Decimal("149000")
    assert av.redondear(Decimal("99.6"), "USD") == Decimal("100")


# ---------------------------------------------------------------------------
# AD: avisos con base
# ---------------------------------------------------------------------------


def test_ad1_avisos_del_escenario(db, monkeypatch):
    """
    AD1: Mercado Pago rinde 22,8% (fondo): Disponible y Vacaciones pierden contra 2,3%;
    Galicia (caja sin fuente) no rinde: Pesos por lo que pasa de $60.000 y Ahorro todo;
    Santander no pasa del gasto del mes pero cobra comisiones; Dólares y el plazo fijo nada.
    """
    esc = _escenario(db)
    _tasa(db, "Mercado Fondo - Clase A", "22.8")
    _comision(db, esc["santander"], date(2026, 11, 3))
    _comision(db, esc["santander"], date(2026, 9, 3))
    _comision(db, esc["pesos"], date(2026, 8, 3))  # fuera de los 3 meses
    avisos = _avisos(db, esc, monkeypatch)
    por_cuenta = {(a.billetera_id, a.tipo): a for a in avisos}
    assert set(por_cuenta) == {
        (esc["disponible"].id, "inflacion"),
        (esc["vacaciones"].id, "inflacion"),
        (esc["pesos"].id, "no_rinde"),
        (esc["ahorro"].id, "no_rinde"),
        (esc["santander"].id, "mantenimiento"),
    }
    assert por_cuenta[(esc["disponible"].id, "inflacion")].texto == (
        "Rinde 1,9% por mes y la inflación esperada es 2,3%: pierde unos $1.300 por mes."
    )
    assert por_cuenta[(esc["vacaciones"].id, "inflacion")].texto == (
        "Rinde 1,9% por mes y la inflación esperada es 2,3%: pierde unos $600 por mes."
    )
    assert por_cuenta[(esc["pesos"].id, "no_rinde")].texto == (
        "$40.000 de esta cuenta no rinden nada."
    )
    assert por_cuenta[(esc["ahorro"].id, "no_rinde")].monto == Decimal("200000")
    assert por_cuenta[(esc["santander"].id, "mantenimiento")].monto == Decimal("102000")


def test_ad2_sin_gasto_del_mes_y_fuente_sin_dato(db, monkeypatch):
    """AD2: sin gasto de un mes el día a día no avisa; con fuente sin dato tampoco (no se sabe)."""
    esc = _escenario(db)
    avisos = _avisos(db, esc, monkeypatch, gasto=None)
    tipos = {(a.billetera_id, a.tipo) for a in avisos}
    assert tipos == {(esc["ahorro"].id, "no_rinde")}


def test_ad3_tope_y_tasa_manual_cero(db, monkeypatch):
    """AD3: Ualá 1.200.000 con tope 1.000.000: tope e inflación; tasa manual 0: no rinde."""
    esc = _escenario(db)
    uala = _cuenta(db, esc["usuario"], "Ualá", 8, entidad_id="uala", saldo=Decimal("1200000"))
    _tasa(db, "UALA", "24", tope="1000000", fuente="argentinadatos_cuentas")
    db.get(Billetera, esc["disponible"].id).tna = Decimal("0")
    db.commit()
    avisos = _avisos(db, esc, monkeypatch, gasto="5000000")
    de_uala = [a for a in avisos if a.billetera_id == uala.id]
    assert [a.tipo for a in de_uala] == ["tope", "inflacion"]
    assert de_uala[0].texto == "$200.000 están por encima del tope de $1.000.000 y no rinden."
    assert de_uala[1].texto == (
        "Rinde 2% por mes y la inflación esperada es 2,3%: pierde unos $3.000 por mes."
    )
    disp = [a for a in avisos if a.billetera_id == esc["disponible"].id]
    assert [a.tipo for a in disp] == []  # 320.000 no pasa del gasto de 5.000.000


def test_ad4_campana_una_vez_por_mes(db, monkeypatch):
    """AD4: el aviso del mes es el de más plata, una sola vez en el mes; sin avisos, nada."""
    esc = _escenario(db)
    monkeypatch.setattr(av, "gasto_de_un_mes", lambda *_a, **_k: Decimal("60000"))
    monkeypatch.setattr(
        "app.services.inflacion_esperada_service.inflacion_esperada", lambda *_a, **_k: None
    )
    u = esc["usuario"]
    assert av.avisar_del_mes(db, u, HOY) is True
    notifs = db.execute(select(Notificacion)).scalars().all()
    assert len(notifs) == 1
    n = notifs[0]
    assert n.tipo == TipoNotificacion.AVISO_CUENTA
    assert n.mensaje == "$200.000 de Galicia · Ahorro no rinden nada."
    assert n.deep_link == f"/app/billeteras/{esc['ahorro'].id}"
    assert n.grupo_agrupacion == "AVISO_CUENTA_202611"
    assert av.avisar_del_mes(db, u, date(2026, 11, 28)) is False
    assert av.avisar_del_mes(db, u, date(2026, 12, 1)) is True


def test_ad5_ruta_web(db, monkeypatch, cliente):
    """AD5: GET /avisos-cuentas devuelve los avisos de la persona."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    monkeypatch.setattr(av, "gasto_de_un_mes", lambda *_a, **_k: None)
    monkeypatch.setattr("app.routers.avisos_cuentas.hoy_argentina", lambda: HOY)
    r = client.get("/avisos-cuentas")
    assert r.status_code == 200
    datos = r.json()
    assert [(d["billetera_id"], d["tipo"]) for d in datos] == [
        (str(esc["ahorro"].id), "no_rinde")
    ]
    assert datos[0]["texto"] == "$200.000 de esta cuenta no rinden nada."


# ---------------------------------------------------------------------------
# PW: plazo fijo vencido en la web (3A)
# ---------------------------------------------------------------------------


def test_pw1_listar_vencidos(db, cliente):
    """PW1: el vencido trae total, días, tasa de antes y de hoy y la cuenta de destino."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf = _pf_vencido(db, esc)
    _tasa(db, "PF galicia", "28", fuente="argentinadatos_pf")
    r = client.get("/plazos-fijos/vencidos")
    assert r.status_code == 200
    datos = r.json()
    assert len(datos) == 1
    d = datos[0]
    assert d["billetera_id"] == str(pf.id)
    assert d["billetera_nombre"] == "Galicia" and d["dias"] == 30
    assert Decimal(d["total"]) == Decimal("102465.75")
    assert Decimal(d["tna"]) == Decimal("30") and Decimal(d["tna_hoy"]) == Decimal("28")
    assert d["meta_nombre"] is None and d["cuenta_destino"] == "Galicia · Pesos"


def test_pw2_renovar_con_la_tasa_de_hoy(db, cliente):
    """PW2: renovar sin tasa toma la de hoy del banco (28%) y los mismos días."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf = _pf_vencido(db, esc)
    _tasa(db, "PF galicia", "28", fuente="argentinadatos_pf")
    r = client.post(f"/plazos-fijos/{pf.id}/renovar", json={})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["accion"] == "renovado" and Decimal(d["tna"]) == Decimal("28")
    assert d["fecha_vencimiento"] == "2026-12-18"
    db.expire_all()
    pf = db.get(Billetera, pf.id)
    assert pf.pf_monto == Decimal("102465.75") and pf.tna == Decimal("28")


def test_pw3_renovar_sin_tasa_de_hoy_sigue_la_de_antes_y_con_datos(db, cliente):
    """PW3: sin dato del banco sigue al 30%; con días y tasa usa esos; valida rangos."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf = _pf_vencido(db, esc)
    r = client.post(f"/plazos-fijos/{pf.id}/renovar", json={"dias": 20})
    assert r.status_code == 400
    assert _detalle(r) == "El plazo fijo va de 30 días a 10 años. Elegí otro plazo."
    r = client.post(f"/plazos-fijos/{pf.id}/renovar", json={"tna": 1500})
    assert r.status_code == 400
    r = client.post(f"/plazos-fijos/{pf.id}/renovar", json={"dias": 60, "tna": 27.5})
    assert r.status_code == 200
    assert r.json()["fecha_vencimiento"] == "2027-01-17"
    assert Decimal(r.json()["tna"]) == Decimal("27.5")
    r = client.post(f"/plazos-fijos/{pf.id}/renovar", json={})
    assert r.status_code == 400 and _detalle(r) == "Ese plazo fijo todavía no venció."
    r = client.post(f"/plazos-fijos/{esc['pesos'].id}/renovar", json={})
    assert r.status_code == 404


def test_pw4_volvio_a_la_cuenta(db, cliente):
    """PW4: volvió: el total pasa a Galicia · Pesos y el plazo fijo se archiva."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf = _pf_vencido(db, esc)
    r = client.post(f"/plazos-fijos/{pf.id}/volvio", json={})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["destino_nombre"] == "Galicia · Pesos"
    assert Decimal(d["monto"]) == Decimal("102465.75")
    db.expire_all()
    assert db.get(Billetera, pf.id).estado == EstadoBilletera.ARCHIVADA
    assert db.get(Billetera, esc["pesos"].id).saldo_actual == Decimal("202465.75")


def test_pw5_idempotencia(db, cliente):
    """PW5: la misma clave devuelve lo mismo y no vuelve a pasar la plata."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf = _pf_vencido(db, esc)
    h = {"Idempotency-Key": "pw5-clave-1"}
    r1 = client.post(f"/plazos-fijos/{pf.id}/volvio", json={}, headers=h)
    r2 = client.post(f"/plazos-fijos/{pf.id}/volvio", json={}, headers=h)
    assert r1.status_code == r2.status_code == 200 and r1.json() == r2.json()
    db.expire_all()
    assert db.get(Billetera, esc["pesos"].id).saldo_actual == Decimal("202465.75")


# ---------------------------------------------------------------------------
# PM: plazo fijo de una meta (4A)
# ---------------------------------------------------------------------------


def _pf_de_meta(db: Session, esc: dict) -> tuple[Billetera, Meta]:
    pf = _pf_vencido(db, esc)
    meta = _meta(db, esc, "Auto", "2000000")
    db.add(MetaCuenta(meta_id=meta.id, billetera_id=pf.id))
    db.commit()
    return pf, meta


def test_pm1_web_pide_saber_si_sigue(db, cliente):
    """PM1: sin decir si sigue para la meta, 400 y nada cambia; el listado trae la meta."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf, meta = _pf_de_meta(db, esc)
    assert client.get("/plazos-fijos/vencidos").json()[0]["meta_nombre"] == "Auto"
    r = client.post(f"/plazos-fijos/{pf.id}/volvio", json={})
    assert r.status_code == 400
    assert _detalle(r) == "Falta saber si la plata sigue siendo para la meta."
    db.expire_all()
    assert db.get(Billetera, pf.id).estado == EstadoBilletera.ACTIVA


def test_pm2_si_pasa_a_un_apartado_de_la_meta(db, cliente):
    """PM2: Sí: apartado Galicia · Auto con el total, unido a la meta; avance igual."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf, meta = _pf_de_meta(db, esc)
    r = client.post(f"/plazos-fijos/{pf.id}/volvio", json={"sigue_para_meta": True})
    assert r.status_code == 200, r.text
    assert r.json()["destino_nombre"] == "Galicia · Auto"
    db.expire_all()
    ap = db.get(Billetera, uuid.UUID(r.json()["destino_id"]))
    assert ap.tipo_cuenta == TipoCuenta.APARTADO and ap.saldo_actual == Decimal("102465.75")
    assert ap.contenedor_id == esc["pesos"].contenedor_id
    filas = db.execute(select(MetaCuenta)).scalars().all()
    assert [(f.meta_id, f.billetera_id) for f in filas] == [(meta.id, ap.id)]
    assert metas_cuentas_service.avance_meta(db, db.get(Meta, meta.id)) == Decimal("102465.75")
    assert db.get(Billetera, esc["pesos"].id).saldo_actual == Decimal("100000")


def test_pm3_no_separa_la_meta(db, cliente):
    """PM3: No: el total va a Galicia · Pesos y la meta queda sin el plazo fijo."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf, _ = _pf_de_meta(db, esc)
    r = client.post(f"/plazos-fijos/{pf.id}/volvio", json={"sigue_para_meta": False})
    assert r.status_code == 200
    assert r.json()["destino_nombre"] == "Galicia · Pesos"
    assert db.execute(select(func.count()).select_from(MetaCuenta)).scalar() == 0


def test_pm4_renovado_sigue_en_la_meta(db, cliente):
    """PM4: renovar un plazo fijo de una meta no pregunta y sigue unido."""
    client, estado = cliente
    esc = _escenario(db)
    estado["usuario"] = esc["usuario"]
    pf, meta = _pf_de_meta(db, esc)
    assert client.post(f"/plazos-fijos/{pf.id}/renovar", json={}).status_code == 200
    fila = db.execute(select(MetaCuenta)).scalars().one()
    assert fila.billetera_id == pf.id and fila.meta_id == meta.id


def test_pm5_whatsapp_pregunta_y_si(db, monkeypatch):
    """PM5: por WhatsApp, 'volvió a mi cuenta' pregunta si sigue para la meta; 'sí' la deja."""
    esc = _escenario(db)
    pf, meta = _pf_de_meta(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "el plazo fijo volvió a mi cuenta")
    assert enviados[-1] == "¿Sigue siendo para la meta Auto?\n1. Sí\n2. No"
    _enviar(TEL, "sí")
    assert enviados[-1] == "Listo. Pasé $102.466 a Galicia · Auto, para tu meta Auto."
    for t in enviados[-2:]:
        assert problemas_texto_wpp(t) == []
    db.expire_all()
    fila = db.execute(select(MetaCuenta)).scalars().one()
    assert db.get(Billetera, fila.billetera_id).nombre == "Auto"
    assert db.get(Billetera, pf.id).estado == EstadoBilletera.ARCHIVADA


def test_pm6_whatsapp_con_monto_y_2(db, monkeypatch):
    """PM6: 'volvió con 103000' y después '2': pasa $103.000 a Galicia · Pesos y separa."""
    esc = _escenario(db)
    _pf_de_meta(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "volvió el plazo fijo con 103000")
    assert enviados[-1] == "¿Sigue siendo para la meta Auto?\n1. Sí\n2. No"
    _enviar(TEL, "2")
    assert enviados[-1] == "Listo. Pasé $103.000 a Galicia · Pesos."
    assert db.execute(select(func.count()).select_from(MetaCuenta)).scalar() == 0


def test_pm7_whatsapp_renovar_con_la_tasa_de_hoy(db, monkeypatch):
    """PM7: 'renové el plazo fijo' sin tasa usa la de hoy del banco y la dice."""
    esc = _escenario(db)
    _pf_vencido(db, esc)
    _tasa(db, "PF galicia", "28", fuente="argentinadatos_pf")
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "renové el plazo fijo")
    assert enviados[-1] == "Listo. Lo renové con $102.466 al 28% hasta el 18/12."
    assert problemas_texto_wpp(enviados[-1]) == []


def test_pm8_whatsapp_renovar_con_dias_fuera_de_rango(db, monkeypatch):
    """PM8: 'a 10 días' responde la regla y no renueva."""
    esc = _escenario(db)
    pf = _pf_vencido(db, esc)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "renové el plazo fijo a 10 días")
    assert enviados[-1] == pfv.TEXTO_DIAS_RENOVAR
    db.expire_all()
    assert db.get(Billetera, pf.id).pf_fecha_vencimiento == date(2026, 11, 18)


# ---------------------------------------------------------------------------
# MA: meta completa por el saldo de sus cuentas
# ---------------------------------------------------------------------------


def test_ma1_meta_completa_por_saldo_avisa_una_vez(db, monkeypatch):
    """MA1: Vacaciones (150.000) unida a una meta de 150.000: aviso N4 una sola vez."""
    esc = _escenario(db)
    meta = _meta(db, esc, "Playa", "150000")
    db.add(MetaCuenta(meta_id=meta.id, billetera_id=esc["vacaciones"].id))
    db.commit()
    monkeypatch.setattr(av, "avisar_del_mes", lambda *_a, **_k: False)
    avisos_diarios_v6.correr_avisos_v6(db, esc["usuario"], HOY)
    db.expire_all()
    assert db.get(Meta, meta.id).estado == EstadoMeta.COMPLETADA
    notifs = db.execute(
        select(Notificacion).where(Notificacion.tipo == TipoNotificacion.META_ALCANZADA)
    ).scalars().all()
    assert len(notifs) == 1
    assert notifs[0].mensaje == "¡Completaste tu meta Playa!\nJuntaste $150.000."
    assert notifs[0].grupo_agrupacion == f"META_ALCANZADA_{meta.id}"
    m = db.get(Meta, meta.id)
    m.estado = EstadoMeta.ACTIVA
    db.commit()
    avisos_diarios_v6.correr_avisos_v6(db, esc["usuario"], HOY)
    assert db.execute(
        select(func.count()).select_from(Notificacion).where(
            Notificacion.tipo == TipoNotificacion.META_ALCANZADA
        )
    ).scalar() == 1


def test_ma2_meta_pausada_no_cambia(db, monkeypatch):
    """MA2: una meta pausada no se toca ni avisa."""
    esc = _escenario(db)
    meta = _meta(db, esc, "Playa", "100000")
    meta.estado = EstadoMeta.PAUSADA
    db.add(MetaCuenta(meta_id=meta.id, billetera_id=esc["vacaciones"].id))
    db.commit()
    monkeypatch.setattr(av, "avisar_del_mes", lambda *_a, **_k: False)
    avisos_diarios_v6.correr_avisos_v6(db, esc["usuario"], HOY)
    assert db.get(Meta, meta.id).estado == EstadoMeta.PAUSADA
    assert db.execute(select(func.count()).select_from(Notificacion)).scalar() == 0


# ---------------------------------------------------------------------------
# N7: cuota sin tarjeta
# ---------------------------------------------------------------------------


def test_n7_con_la_cuenta():
    """N7: con la cuenta dice de dónde sale; sin cuenta, el texto de siempre."""
    txt = texto_cuota_sin_tarjeta_vence(
        2, 4, "Heladera", date(2026, 12, 15), Decimal("40000"), "ARS",
        cuenta="Mercado Pago · Disponible",
    )
    assert txt == "La cuota 2 de 4 de Heladera sale de Mercado Pago · Disponible el 15/12: $40.000."
    assert problemas_texto_web(txt) == []
    assert texto_cuota_sin_tarjeta_vence(
        2, 4, "Heladera", date(2026, 12, 15), Decimal("40000"), "ARS"
    ) == "La cuota 2 de 4 de Heladera vence el 15/12: $40.000."


def test_mg1_migracion_aviso_cuenta():
    """MG1: head único f3a5c7e9b1d4 sobre e7f1a3c5b9d2; el modelo tiene AVISO_CUENTA."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_heads() == ["d5a7c9e1f3b6"]
    assert script.get_revision("f3a5c7e9b1d4").down_revision == "e7f1a3c5b9d2"
    assert TipoNotificacion.AVISO_CUENTA.value == "AVISO_CUENTA"
