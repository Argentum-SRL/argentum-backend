# -*- coding: utf-8 -*-
"""Revisión: casos dirigidos de la compra con tarjeta en un pago. Corre igual en la rama y en main."""
import csv, io, zipfile
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import select

from tests.test_tarjeta_un_pago_modulos import *  # noqa: F401,F403
from tests.test_tarjeta_un_pago_modulos import _sqlite_compat, db, e, entorno, comprar, hijas  # noqa
from tests.reloj import fijar_hoy
from app.models.suscripcion import EstadoSuscripcion, FrecuenciaSuscripcion, Suscripcion
from app.models.historial_suscripcion import HistorialSuscripcion
from app.models.notificacion import Notificacion
from app.services.cobro_suscripcion_service import _cobrar_suscripcion
from app.services.permitirse_service import recolectar

for _n in [n for n in globals() if n.startswith("test_")]:
    del globals()[_n]


def sueldo(db, e, meses=range(5, 13)):
    c = Categoria(id=uuid4(), nombre="Sueldo", tipo=TipoCategoria.INGRESO, estado=EstadoCategoria.ACTIVA); db.add(c); db.flush()
    for m in meses:
        transaccion_service.crear_transaccion(db, e["usuario"].id, TransaccionCreate(tipo=TipoTransaccion.INGRESO, monto=D(1000000), fecha=date(2026, m, 1),
            descripcion="Sueldo", categoria_id=c.id, metodo_pago=MetodoPago.TRANSFERENCIA, moneda=Moneda.ARS, billetera_id=e["billetera"].id))


def susc(db, e, monto, tarjeta, desde=date(2026, 4, 15)):
    s = Suscripcion(id=uuid4(), usuario_id=e["usuario"].id, nombre="Gimnasio", proximo_cobro=desde, estado=EstadoSuscripcion.ACTIVA, frecuencia=FrecuenciaSuscripcion.MENSUAL,
                    categoria_id=e["otros"].id, billetera_id=None if tarjeta else e["billetera"].id, tarjeta_id=e["tarjeta"].id if tarjeta else None)
    db.add(s); db.flush()
    db.add(HistorialSuscripcion(id=uuid4(), suscripcion_id=s.id, monto=D(monto), moneda=Moneda.ARS, vigente_desde=date(2026, 1, 1))); db.flush()
    return s


def _permitirse_susc(db, e, con_tarjeta):
    """Cobra 1.000.000; súper 300.000 y gimnasio 100.000 por mes, los dos con débito o los dos con tarjeta."""
    u, hoy = e["usuario"], date(2026, 12, 15)
    e["usd"].saldo_inicial = e["usd"].saldo_actual = D(0); sueldo(db, e)
    s = susc(db, e, 100000, con_tarjeta, date(2026, 4, 15) if con_tarjeta else date(2026, 5, 10))
    while s.proximo_cobro <= hoy:
        assert _cobrar_suscripcion(db, s, hoy)
    for m in range(5, 13):
        if con_tarjeta:
            comprar(db, e, date(2026, m - 1, 15), "300000")
        else:
            transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(tipo=TipoTransaccion.EGRESO, monto=D(300000), moneda=Moneda.ARS, fecha=date(2026, m, 10),
                descripcion="Coto", categoria_id=e["cat_alim"].id, metodo_pago=MetodoPago.DEBITO, billetera_id=e["billetera"].id))
    if con_tarjeta:
        comprar(db, e, date(2026, 12, 12), "300000")
    db.flush()
    for c in db.execute(select(Cuota)).scalars():
        c.pagada = c.fecha_vencimiento <= hoy
    db.commit()
    d = recolectar(db, u, hoy=hoy)
    print("tarjeta" if con_tarjeta else "debito", "margenes", d.margenes[:3], "susc", d.suscripciones, "variable", d.gasto_variable, "sobrante", d.sobrante, "lib", d.liberaciones[:3], "libre", d.libre)
    return d


def test_permitirse_susc_debito(db, e): assert _permitirse_susc(db, e, False).margenes[:3] == [D("600000.00")] * 3
def test_permitirse_susc_tarjeta(db, e): assert _permitirse_susc(db, e, True).margenes[:3] == [D("600000.00")] * 3


@pytest.mark.parametrize("tarjeta", [False, True])
def test_susc_cuenta_una_vez_en_todos(db, e, monkeypatch, tarjeta):
    hoy = date(2026, 12, 15); fijar_hoy(monkeypatch, hoy)
    s = susc(db, e, 100000, tarjeta, date(2026, 11, 10) if tarjeta else date(2026, 12, 10))
    _cobrar_suscripcion(db, s, hoy); db.commit()
    f = [t for t in db.execute(select(Transaccion).where(condicion_gasto(e["usuario"].id, date(2026, 12, 1), date(2026, 12, 31), hoy=hoy))).scalars()]
    assert [t.monto for t in f] == [D(100000)]
    c = compromisos_service.calcular_compromisos_mensuales(db, e["usuario"], hoy=hoy, moneda=Moneda.ARS)
    v = compromisos_service.calcular_gasto_variable_tipico(db, e["usuario"], hoy=date(2027, 1, 15), moneda=Moneda.ARS)
    assert c.suscripciones == D(100000) and v == 0


# --- importar: el flujo de la web filtra lo que ya estaba
def _importar_web(db, e, cruda, incluir=None):
    from app.routers import importacion as r
    imp = ImportacionResumen(id=uuid4(), usuario_id=e["usuario"].id, admin_id=e["usuario"].id, tarjeta_id=e["tarjeta"].id, banco_detectado="galicia", nombre_archivo="r.pdf",
        estado=EstadoImportacion.PENDIENTE_CONFIRMACION if hasattr(EstadoImportacion, "PENDIENTE_CONFIRMACION") else list(EstadoImportacion)[0], total_detectadas=0, total_importadas=0, total_duplicadas=0,
        transacciones_parseadas=[t.model_dump(mode="json") for t in cruda])
    db.add(imp); db.commit()
    dup, vistos = [], __import__("collections").Counter()
    for t in cruda:
        h = persistencia_service.calcular_import_hash(e["usuario"].id, e["tarjeta"].id, t.fecha, t.monto, t.descripcion, t.cuota_actual)
        if hasattr(persistencia_service, "hash_de_repetida"): h = persistencia_service.hash_de_repetida(h, vistos)
        dup.append(persistencia_service.existe_transaccion_duplicada(db, e["usuario"].id, h))
    van = [t for i, t in enumerate(cruda) if (incluir[i] if incluir else not dup[i])]
    res = persistencia_service.importar_transacciones_resumen(db, e["usuario"].id, e["tarjeta"].id, imp.id, e["billetera"].id, e["usd"].id, van)
    return dup, res


def test_importar_la_segunda_igual_despues(db, e):
    """El resumen tiene dos cafés iguales. La primera vez se marcó uno solo; después se vuelve a subir para traer el otro."""
    cafe = lambda: TransaccionCruda(fecha=date(2026, 9, 9), descripcion="CAFE", monto=D(4000), moneda="ARS", categoria_id=e["otros"].id)
    _, r = _importar_web(db, e, [cafe(), cafe()], [True, False]); assert r["importadas"] == 1
    dup, r = _importar_web(db, e, [cafe(), cafe()])
    print("marcadas como repetidas", dup, r)
    assert dup == [True, False] and r["importadas"] == 1


# --- dólares
@pytest.mark.parametrize("pagar", [None, date(2026, 11, 20)])
def test_dolares_en_tarjeta_en_pesos_pagados_con_pesos(db, e, monkeypatch, pagar):
    """Compra en dólares con la Visa en pesos, pagada con pesos: cuenta una vez, en pesos, por lo que salió."""
    u = e["usuario"]; fijar_hoy(monkeypatch, date(2026, 11, 5))
    transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(tipo=TipoTransaccion.EGRESO, monto=D(100), moneda=Moneda.USD, fecha=date(2026, 11, 5),
        descripcion="Steam", categoria_id=e["otros"].id, metodo_pago=MetodoPago.CREDITO, billetera_id=e["usd"].id, tarjeta_id=e["tarjeta"].id,
        estado_verificacion=CONFIRMADA, info_cuotas=InfoCuotas(cantidad_cuotas=1, monto_total=D(100))))
    if pagar:
        fijar_hoy(monkeypatch, pagar)
        pago_resumen_service.pagar_resumen_tarjeta(db, u.id, e["tarjeta"].id, fecha_pago=pagar, billetera_id=e["billetera"].id, moneda=Moneda.USD,
            pesificar=True, cotizacion_personalizada=D(1500), monto_percepcion_personalizado=D(0))
    hoy = date(2026, 12, 20); fijar_hoy(monkeypatch, hoy); db.expire_all()
    fs = [(t.fecha, t.moneda.value, t.monto) for t in db.execute(select(Transaccion).where(
        condicion_gasto(u.id, date(2026, 11, 1), date(2026, 12, 31), hoy=hoy))).scalars()]
    v = db.execute(select(Cuota)).scalar_one().fecha_vencimiento
    print(fs, v)
    assert fs == [(pagar, "ARS", D(150000)) if pagar else (v, "USD", D(100))]


# --- $0 al cancelar
@pytest.mark.parametrize("como", ["prepagar", "cancelar"])
def test_cancelar_un_pago_no_deja_fila_en_cero(db, e, monkeypatch, como):
    fijar_hoy(monkeypatch, date(2026, 12, 20)); c = comprar(db, e, date(2026, 12, 5), "30000")
    if como == "prepagar": cuotas_service.prepagar_grupo(db, c.grupo_cuotas_id, e["usuario"].id, e["billetera"].id)
    else: cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, e["usuario"].id)
    r = historial_service.listar_movimientos(db, e["usuario"].id, hoy=date(2026, 12, 20), limit=100)
    f = [(m.titulo, m.fecha, m.monto, m.cuenta_como, getattr(m, "cuenta_el", None)) for m in list(r.items) + list(r.proximos)]
    print(f); assert all(x[2] != 0 for x in f)


# --- WhatsApp
def _preguntar(db, e, texto):
    from app.routers.whatsapp import gastos
    with patch.object(gastos.whatsapp_service, "enviar_whatsapp") as env:
        assert gastos.manejar_consulta_gastos(texto, e["usuario"], db, "549")
        return env.call_args[0][1]


def test_wpp_cuanto_gaste_hoy(db, e, monkeypatch):
    fijar_hoy(monkeypatch, date(2026, 12, 5)); comprar(db, e, date(2026, 12, 5), "30000")
    m = _preguntar(db, e, "cuánto gasté hoy?"); print(m); assert "no anotaste gastos" not in m


def test_wpp_mes_igual_a_web(db, e, monkeypatch):
    fijar_hoy(monkeypatch, date(2026, 12, 20)); comprar(db, e, date(2026, 11, 5), "30000"); comprar(db, e, date(2026, 12, 5), "7000")
    m = _preguntar(db, e, "cuánto gasté este mes?"); assert "$30.000" in m and "37" not in m


# --- corregir (WhatsApp manda la compra; la web puede mandar la cuota)
@pytest.mark.parametrize("campo", ["monto", "fecha", "billetera_id"])
@pytest.mark.parametrize("desde", ["compra", "cuota"])
def test_corregir(db, e, monkeypatch, campo, desde):
    fijar_hoy(monkeypatch, date(2026, 12, 6)); c = comprar(db, e, date(2026, 12, 5), "30000")
    obj = c if desde == "compra" else hijas(db, c)[0]
    val = {"monto": D(25000), "fecha": date(2026, 11, 20), "billetera_id": e["usd"].id}[campo]
    try:
        transaccion_service.actualizar_transaccion(db, e["usuario"].id, obj.id, TransaccionUpdate(**{campo: val}))
    except Exception as ex:
        print(campo, desde, "rechaza:", getattr(ex, "detail", ex)); db.rollback()
    db.expire_all(); h = hijas(db, c)[0]; q = db.execute(select(Cuota)).scalar_one(); g = db.get(GrupoCuotas, c.grupo_cuotas_id)
    print(campo, desde, "compra", c.fecha, c.monto, "cuota", h.fecha, h.monto, q.fecha_vencimiento, q.monto_proyectado, q.monto_real, g.monto_total)
    assert c.monto == h.monto == q.monto_proyectado == g.monto_total and h.fecha == q.fecha_vencimiento
    assert c.billetera_id == h.billetera_id
    from app.services import calendario_tarjeta_service
    assert calendario_tarjeta_service.resumen_de_compra(e["tarjeta"], c.fecha, proximo_resumen=False)[1] == h.fecha


# --- datos viejos: la compra y su cuota quedaron con distinta categoría / nombre
def test_viejo_distinta_categoria(db, e, monkeypatch):
    hoy = date(2026, 12, 20); fijar_hoy(monkeypatch, hoy); c = comprar(db, e, date(2026, 11, 5), "30000"); h = hijas(db, c)[0]
    c.categoria_id, c.subcategoria_id, c.descripcion = e["salud"].id, e["farmacia"].id, "Farmacity"; db.commit()
    u = e["usuario"]; a, b = date(2026, 12, 1), date(2026, 12, 31); usos = {}
    for n, cat in (("alim", e["cat_alim"]), ("salud", e["salud"])):
        usos[n] = (gastos_consulta_service.calcular_gastos_periodo(db, u.id, a, b, categoria_id=cat.id)["ars"]["total"],
                   sum(f.monto for f in gasto_filas.filas_gasto(db, u.id, a, b, hoy) if f.categoria == cat.nombre),
                   (lambda r: r.totales["ARS"].gastos if "ARS" in r.totales else D(0))(historial_service.listar_movimientos(db, u.id, fecha_desde=a, fecha_hasta=b, categoria_id=cat.id, hoy=hoy)))
    print(usos); assert all(len({D(str(x)) for x in v}) == 1 for v in usos.values()) and sum(D(str(v[0])) for v in usos.values()) == 30000


# --- presupuesto y su aviso
def test_presupuesto_avisa_cuando_cuenta(db, e, monkeypatch):
    u = e["usuario"]; fijar_hoy(monkeypatch, date(2026, 12, 5))
    p = Presupuesto(id=uuid4(), usuario_id=u.id, nombre="Comida", monto=D(10000), periodo=PeriodoPresupuestoTipo.MENSUAL, moneda=Moneda.ARS, estado=EstadoPresupuesto.ACTIVO,
                    renovacion=RenovacionPresupuesto.AUTOMATICA, fecha_creacion=datetime.now(timezone.utc)); db.add(p); db.flush()
    db.add(PresupuestoCategoria(presupuesto_id=p.id, categoria_id=e["cat_alim"].id)); db.commit()
    comprar(db, e, date(2026, 12, 5), "30000"); db.commit()
    n = lambda: [x.mensaje for x in db.execute(select(Notificacion)).scalars()]
    assert n() == [], n()
    pago_resumen_service.pagar_resumen_tarjeta(db, u.id, e["tarjeta"].id, fecha_pago=date(2026, 12, 5), fecha_resumen=date(2027, 1, 10), billetera_id=e["billetera"].id, moneda=Moneda.ARS); db.commit()
    print(n()); assert len(n()) >= 1


def test_csv_una_vez(db, e, monkeypatch):
    from app.services.exportacion_datos_service import exportar_zip
    comprar(db, e, date(2026, 11, 5), "30000", desc="Vencida"); comprar(db, e, date(2026, 12, 5), "7000", desc="Espera"); db.commit()
    hoy = date(2026, 12, 20); fijar_hoy(monkeypatch, hoy)
    z = zipfile.ZipFile(io.BytesIO(exportar_zip(db, e["usuario"].id, hoy)))
    filas = [f for f in csv.reader(io.StringIO(z.read("movimientos.csv").decode("utf-8-sig")), delimiter=";")]
    print(filas); assert sorted((f[2], f[6]) for f in filas[1:]) == [("Espera", "Nada"), ("Vencida", "Gasto")]


@pytest.mark.parametrize("desde", ["compra", "cuota"])
def test_corregir_otra_cuenta_en_pesos(db, e, monkeypatch, desde):
    fijar_hoy(monkeypatch, date(2026, 12, 6)); c = comprar(db, e, date(2026, 12, 5), "30000")
    b = Billetera(id=uuid4(), usuario_id=e["usuario"].id, nombre="Efectivo", moneda=Moneda.ARS, saldo_inicial=D(50000), saldo_actual=D(50000), fecha_saldo=date(2026, 1, 1), es_inversion=False, estado=EstadoBilletera.ACTIVA)
    db.add(b); db.commit(); obj = c if desde == "compra" else hijas(db, c)[0]
    try:
        transaccion_service.actualizar_transaccion(db, e["usuario"].id, obj.id, TransaccionUpdate(billetera_id=b.id))
    except Exception as ex:
        print(desde, "rechaza:", getattr(ex, "detail", ex)); db.rollback()
    db.expire_all(); h = hijas(db, c)[0]
    print(desde, c.billetera.nombre, h.billetera.nombre, "saldo efectivo", b.saldo_actual, "tarjeta", c.tarjeta_id == h.tarjeta_id)
    assert c.billetera_id == h.billetera_id and b.saldo_actual == 50000
