# -*- coding: utf-8 -*-
"""
tests/test_v7_demo_cuentas.py — La demo de Lucía con varias cuentas (paso V7).

Apartados de Mercado Pago (Mudanza y Verdulería), plazo fijo de Galicia renovado cada 30 días,
meta Mudanza respaldada por los dos, cuotas sin tarjeta (Mercado Crédito), demo vieja que se
pone al día igual que una nueva, reintegros que llegaron después de una corrida y la foto con
el avance de las metas. Desde T9 (7.1) los montos de Galicia incluyen las deudas de la demo
(+481.000,02 al 14/12/2026: lo que le prestaron y le devolvieron menos lo que prestó y pagó).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
import sqlalchemy.types as sa_types

from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.contenedor import Contenedor
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.meta import Meta
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Usuario
from app.services import (
    avisos_cuentas_service,
    cuentas_service,
    metas_cuentas_service,
    pagos_proximos_service,
)
from app.services.conciliacion_service import calcular_saldo_teorico
import app.services.dias_habiles_service as dias_habiles_svc
import scripts.demo.generador as gen
from scripts.demo.cuentas_demo import CuentasDemo
from scripts.demo.persona import EMAIL_DEMO
from tests.test_demo_generador import crear_base_limpia

PW = "PruebaLocal1234!"
HOY = date(2026, 12, 14)


@pytest.fixture(autouse=True)
def _compat(monkeypatch):
    """Lo mismo que prepara tests/test_demo_generador.py para correr la demo en SQLite."""
    had = hasattr(JSONB, "_compiler_dispatcher") and "sqlite" in getattr(
        JSONB._compiler_dispatcher, "specs", {}
    )
    if not had:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")
    orig = sa_types.Uuid.bind_processor

    def _safe(self, dialect):
        proc = orig(self, dialect)
        if proc is None:
            return None

        def process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return process

    monkeypatch.setattr(sa_types.Uuid, "bind_processor", _safe)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    monkeypatch.setattr(dias_habiles_svc, "_obtener_feriados_db_sync", lambda anio: [])
    dias_habiles_svc._feriados_cache.update({a: [] for a in range(2025, 2030)})
    cot = SimpleNamespace(
        promedio=Decimal("1300.00"), venta=Decimal("1300.00"), compra=Decimal("1300.00"), tipo="tarjeta"
    )
    monkeypatch.setattr(
        "app.services.cobro_suscripcion_service.obtener_cotizacion_por_fecha",
        lambda db, tipo, fecha: cot,
    )
    yield
    if not had:
        specs = getattr(getattr(JSONB, "_compiler_dispatcher", None), "specs", None)
        if isinstance(specs, dict):
            specs.pop("sqlite", None)


@pytest.fixture
def db() -> Session:
    session = crear_base_limpia()
    try:
        yield session
    finally:
        session.close()


def _usuario(db: Session) -> Usuario:
    return db.execute(select(Usuario).where(Usuario.email == EMAIL_DEMO)).scalar_one()


def _cuentas(db: Session, usuario: Usuario) -> dict[str, Billetera]:
    return {
        b.nombre_visible: b
        for b in db.execute(select(Billetera).where(Billetera.usuario_id == usuario.id)).scalars()
    }


def _saldos(db: Session) -> dict[str, Decimal]:
    return {k: Decimal(str(b.saldo_actual)) for k, b in _cuentas(db, _usuario(db)).items()}


def _filas(db: Session) -> tuple[set, set]:
    u = _usuario(db)
    txs = {
        (t.fecha, t.descripcion, Decimal(str(t.monto)), t.es_cuota_hija)
        for t in db.execute(select(Transaccion).where(Transaccion.usuario_id == u.id)).scalars()
    }
    trs = {
        (t.fecha, Decimal(str(t.monto)), t.notas)
        for t in db.execute(
            select(TransferenciaInterna).where(TransferenciaInterna.usuario_id == u.id)
        ).scalars()
    }
    return txs, trs


def _demo_vieja(db: Session, hoy: date, monkeypatch) -> None:
    """La demo como la creaba el generador antes de V7."""
    with monkeypatch.context() as mp:
        mp.setattr(gen, "cargar_cuentas_demo", lambda *a, **k: CuentasDemo())
        gen.ejecutar_crear(db, password=PW, hoy=hoy)


def test_dv1_billeteras_y_cuentas(db: Session):
    """DV.1: Galicia con plazo fijo, Mercado Pago con 2 apartados, saldos = teórico, invariantes."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    c = _cuentas(db, u)
    assert set(c) == {
        "Galicia", "Galicia · Plazo fijo", "Mercado Pago", "Mercado Pago · Mudanza",
        "Mercado Pago · Verdulería", "Efectivo", "Efectivo · Dólares", "Balanz",
    }
    assert c["Galicia · Plazo fijo"].contenedor_id == c["Galicia"].contenedor_id
    assert c["Mercado Pago · Mudanza"].contenedor_id == c["Mercado Pago"].contenedor_id
    assert c["Mercado Pago · Verdulería"].contenedor_id == c["Mercado Pago"].contenedor_id
    assert c["Galicia · Plazo fijo"].tipo_cuenta == TipoCuenta.INVERSION
    assert c["Mercado Pago · Mudanza"].proposito_apartado == PropositoApartado.AHORRO
    assert c["Mercado Pago · Verdulería"].proposito_apartado == PropositoApartado.GASTOS_MES
    assert c["Mercado Pago"].principal_de_moneda is True
    for nombre, b in c.items():
        assert Decimal(str(b.saldo_actual)) == calcular_saldo_teorico(db, b.id, hasta=HOY), nombre
    assert cuentas_service.verificar_invariantes(db) == []
    assert len(db.execute(select(Contenedor).where(Contenedor.usuario_id == u.id)).scalars().all()) == 4


def test_dv2_montos_de_las_cuentas_nuevas_y_meta(db: Session):
    """DV.2: Verdulería, Mudanza, plazo fijo renovado una vez y avance de la meta Mudanza."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    c = _cuentas(db, u)
    assert _saldos(db)["Galicia"] == Decimal("2983280.22")
    assert _saldos(db)["Mercado Pago · Verdulería"] == Decimal("52696.00")
    assert _saldos(db)["Mercado Pago · Mudanza"] == Decimal("200000.00")
    pf = c["Galicia · Plazo fijo"]
    # 1.000.000 al 29% por 30 días = 23.835,62 (interés simple de 365 días, como el banco)
    assert Decimal(str(pf.saldo_actual)) == Decimal("1023835.62")
    assert (pf.pf_fecha_constitucion, pf.pf_fecha_vencimiento) == (date(2026, 11, 26), date(2026, 12, 26))
    assert Decimal(str(pf.pf_monto)) == Decimal("1023835.62")
    assert Decimal(str(pf.tna)) == Decimal("29.00")
    rend = db.execute(select(RendimientoBilletera).where(RendimientoBilletera.billetera_id == pf.id)).scalars().all()
    assert [Decimal(str(r.monto)) for r in rend] == [Decimal("23835.62")]
    meta = db.execute(select(Meta).where(Meta.usuario_id == u.id, Meta.nombre == "Mudanza")).scalar_one()
    assert Decimal(str(meta.monto_objetivo)) == Decimal("3000000.00")
    assert {b.nombre_visible for b in metas_cuentas_service.cuentas_de_meta(db, meta.id)} == {
        "Galicia · Plazo fijo", "Mercado Pago · Mudanza"
    }
    assert metas_cuentas_service.avance_con_cotizacion(db, meta) == Decimal("1223835.62")


def test_dv3_mercado_credito(db: Session):
    """DV.3: aire acondicionado en 6 cuotas de 90.000 desde Mercado Pago; la de noviembre ya salió."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    grupos = db.execute(
        select(GrupoCuotas).where(GrupoCuotas.usuario_id == u.id, GrupoCuotas.tarjeta_id.is_(None))
    ).scalars().all()
    assert len(grupos) == 1
    cuotas = db.execute(
        select(Cuota).where(Cuota.grupo_id == grupos[0].id).order_by(Cuota.numero_cuota)
    ).scalars().all()
    # el 28/02 y el 28/03 de 2027 son domingo: la cuota pasa al día hábil siguiente
    assert [c.fecha_vencimiento for c in cuotas] == [
        date(2026, 11, 28), date(2026, 12, 28), date(2027, 1, 28),
        date(2027, 3, 1), date(2027, 3, 29), date(2027, 4, 28),
    ]
    assert {Decimal(str(c.monto_proyectado)) for c in cuotas} == {Decimal("90000.00")}
    assert [c.pagada for c in cuotas] == [True, False, False, False, False, False]
    hijas = db.execute(
        select(Transaccion).where(Transaccion.grupo_cuotas_id == grupos[0].id, Transaccion.es_cuota_hija.is_(True))
    ).scalars().all()
    mp = _cuentas(db, u)["Mercado Pago"]
    assert {h.billetera_id for h in hijas} == {mp.id}
    # el pase de Galicia del 27/11 cubre la cuota del 28/11
    pase = db.execute(
        select(TransferenciaInterna).where(
            TransferenciaInterna.usuario_id == u.id,
            TransferenciaInterna.billetera_destino_id == mp.id,
            TransferenciaInterna.fecha == date(2026, 11, 27),
        )
    ).scalar_one()
    assert Decimal(str(pase.monto)) == Decimal("90000.00")
    # el colchón (15/04/2027) todavía no existe
    assert db.execute(select(Transaccion).where(Transaccion.descripcion == "Colchón")).first() is None


def test_dv4_plata_para_gastar_de_la_demo(db: Session):
    """DV.4: suma Galicia, Mercado Pago, Verdulería y efectivo; deja afuera Mudanza, plazo fijo y Balanz."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    with gen._fijar_hoy(HOY):
        disp = pagos_proximos_service.calcular_disponible_libre(
            db=db, usuario=u, fecha_fin_ciclo=date(2026, 12, 24), hoy=HOY
        )
    s = _saldos(db)
    esperado = s["Galicia"] + s["Mercado Pago"] + s["Mercado Pago · Verdulería"] + s["Efectivo"]
    assert esperado == Decimal("3521928.22")
    assert Decimal(str(disp["ars"]["saldo_total"])) == esperado
    assert Decimal(str(disp["usd"]["saldo_total"])) == s["Efectivo · Dólares"]


def test_dv5_demo_vieja_se_pone_al_dia_igual_que_una_nueva(monkeypatch):
    """DV.5: demo de antes de V7 + --ponerse-al-dia = demo nueva; sin descuadres; 2.ª corrida no agrega."""
    vieja = crear_base_limpia()
    nueva = crear_base_limpia()
    try:
        _demo_vieja(vieja, date(2026, 11, 2), monkeypatch)
        assert "Mercado Pago · Mudanza" not in _saldos(vieja)
        res = gen.ejecutar_ponerse_al_dia(vieja, hoy=HOY)
        assert all(f["diferencia"] == Decimal("0.00") for f in res["cuadre_saldos"]["filas"])
        gen.ejecutar_crear(nueva, password=PW, hoy=HOY)
        assert _saldos(vieja) == _saldos(nueva)
        assert _filas(vieja) == _filas(nueva)
        antes = (_saldos(vieja), _filas(vieja))
        gen.ejecutar_ponerse_al_dia(vieja, hoy=HOY)
        assert (_saldos(vieja), _filas(vieja)) == antes
        assert cuentas_service.verificar_invariantes(vieja) == []
    finally:
        vieja.close()
        nueva.close()


def test_dv6_el_plazo_fijo_se_renueva_en_cada_corrida(db: Session):
    """DV.6: al 30/01/2027 el plazo fijo se renovó 3 veces y siguen las cuotas y la meta."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    hoy2 = date(2027, 1, 30)
    gen.ejecutar_ponerse_al_dia(db, hoy=hoy2)
    u = _usuario(db)
    c = _cuentas(db, u)
    pf = c["Galicia · Plazo fijo"]
    assert (pf.pf_fecha_constitucion, pf.pf_fecha_vencimiento) == (date(2027, 1, 25), date(2027, 2, 24))
    rend = db.execute(
        select(RendimientoBilletera).where(RendimientoBilletera.billetera_id == pf.id)
    ).scalars().all()
    assert len(rend) == 3
    for b in c.values():
        assert Decimal(str(b.saldo_actual)) == calcular_saldo_teorico(db, b.id, hasta=hoy2), b.nombre_visible
    meta = db.execute(select(Meta).where(Meta.usuario_id == u.id, Meta.nombre == "Mudanza")).scalar_one()
    assert metas_cuentas_service.avance_con_cotizacion(db, meta) == (
        Decimal(str(pf.saldo_actual)) + Decimal("400000.00")
    )
    pagadas = db.execute(
        select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
            GrupoCuotas.usuario_id == u.id, GrupoCuotas.tarjeta_id.is_(None), Cuota.pagada.is_(True)
        )
    ).scalars().all()
    assert len(pagadas) == 3


def test_dv7_reintegro_que_llego_despues_de_la_corrida(monkeypatch):
    """DV.7: el reintegro del súper del 02/11 (llega el 05/11) se anota al ponerse al día."""
    db = crear_base_limpia()
    try:
        _demo_vieja(db, date(2026, 11, 2), monkeypatch)
        u = _usuario(db)
        compra = db.execute(
            select(Transaccion).where(
                Transaccion.usuario_id == u.id,
                Transaccion.fecha == date(2026, 11, 2),
                Transaccion.descripcion == "Supermercado Coto",
            )
        ).scalar_one()
        reint = select(Transaccion).where(
            Transaccion.reintegro_de_id == compra.id, Transaccion.tipo_espejo == "reintegro"
        )
        assert db.execute(reint).first() is None
        gen.ejecutar_ponerse_al_dia(db, hoy=HOY)
        filas = db.execute(reint).scalars().all()
        assert len(filas) >= 1
        assert {f.fecha for f in filas if not f.es_cuota_hija} == {date(2026, 11, 5)}
    finally:
        db.close()


def test_dv8_reintegro_no_cae_en_un_resumen_pagado(db: Session):
    """DV.8: si ya se pagó un resumen que vence el día del reintegro o después, no se anota."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    compra = db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == u.id,
            Transaccion.fecha == date(2026, 11, 2),
            Transaccion.descripcion == "Supermercado Coto",
        )
    ).scalar_one()
    for r in db.execute(
        select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)
    ).scalars().all():
        db.delete(r)
    db.flush()
    plan = [v for v in gen.construir_plan_completo()["variables"]
            if v.fecha == date(2026, 11, 2) and v.descripcion == "Supermercado Coto"][0]
    gen._completar_reintegro(db, u.id, compra.id, plan, HOY)
    assert db.execute(
        select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)
    ).first() is None


def test_dv9_resumen_y_foto_con_las_cuentas_nuevas(db: Session):
    """DV.9: el resumen lista las cuentas nuevas por nombre visible y la foto trae el avance."""
    from scripts.motor.mediciones import medir_bloque_o

    res = gen.ejecutar_crear(db, password=PW, hoy=HOY)
    for clave in ("Mercado Pago · Verdulería", "Mercado Pago · Mudanza", "Galicia · Plazo fijo"):
        assert res["saldos"][clave]["iguales"] is True
    with gen._fijar_hoy(HOY):
        foto = medir_bloque_o(db, _usuario(db))
    assert foto["metas.mudanza.cuentas_cantidad"] == "2"
    assert foto["metas.mudanza.avance"] == "1223835.62"
    assert foto["metas.mudanza.aportado_fuera"] == "0.00"
    assert foto["metas.viaje_a_brasil.cuentas_cantidad"] == "0"
    assert foto["metas.viaje_a_brasil.avance"] == foto["metas.viaje_a_brasil.acumulado"]


def test_dv10_antes_de_v7_no_se_crea_nada(db: Session):
    """DV.10: con --hoy antes del 25/10/2026 la demo no tiene las cuentas nuevas."""
    gen.ejecutar_crear(db, password=PW, hoy=date(2026, 10, 20))
    assert set(_saldos(db)) == {"Galicia", "Mercado Pago", "Efectivo", "Efectivo · Dólares", "Balanz"}
    assert db.execute(select(Meta).where(Meta.nombre == "Mudanza")).first() is None


def test_dv11_avisos_de_cuenta_en_la_demo(db: Session):
    """DV.11: Galicia (caja de ahorro sin tasa) avisa la plata que pasa de un mes de gastos."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    with gen._fijar_hoy(HOY):
        avisos = avisos_cuentas_service.avisos_de_usuario(
            db, u, HOY, inflacion_mes=lambda: Decimal("2.00")
        )
    c = {b.id: k for k, b in _cuentas(db, u).items()}
    assert [(c[a.billetera_id], a.tipo, a.monto) for a in avisos] == [
        ("Galicia", "no_rinde", Decimal("971705.07"))
    ]


def test_dv12_la_cuota_sin_tarjeta_se_ve_en_la_cuenta(db: Session):
    """DV.12: en la lista de Mercado Pago está la cuota del 28/11 y la del 28/12 en Próximos (las de tarjeta no)."""
    from app.services.historial_service import listar_movimientos

    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    c = _cuentas(db, u)
    res = listar_movimientos(db, u.id, modo="billetera", billetera_id=c["Mercado Pago"].id, limit=200, hoy=HOY)
    pasadas = [(i.fecha, Decimal(str(i.monto)), i.sentido) for i in res.items if i.grupo_cuotas_id]
    assert pasadas == [(date(2026, 11, 28), Decimal("90000.00"), "sale")]
    futuras = [i.fecha for i in res.proximos if i.grupo_cuotas_id]
    assert date(2026, 12, 28) in futuras
    # en Galicia no aparece ninguna cuota de la tarjeta Visa
    gal = listar_movimientos(db, u.id, modo="billetera", billetera_id=c["Galicia"].id, limit=500, hoy=HOY)
    assert [i for i in gal.items + gal.proximos if i.grupo_cuotas_id] == []


def test_dv13_la_demo_recien_puesta_al_dia_no_dice_que_hace_dias_que_no_carga(db: Session):
    """DV.13: los movimientos con fecha futura se cargaron hoy, así que la última carga es hoy."""
    from app.services.frescura_service import calcular_frescura

    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    fr = calcular_frescura(db, _usuario(db).id, hoy=HOY)
    assert (fr.ultima_carga, fr.dias_sin_cargar, fr.datos_viejos) == (HOY, 0, False)
