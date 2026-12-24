# -*- coding: utf-8 -*-
"""
Compra con tarjeta en un pago: cuenta cuando vence el resumen, o el día que se paga si es antes.
Acá se prueba que todos los módulos digan lo mismo: totales, presupuestos, Análisis, historial, consejos,
lo que se repite, ediciones, borrados, compras sin confirmar, reintegros, dólares y resúmenes importados.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.importacion import EstadoImportacion, ImportacionResumen
from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto import (
    EstadoPresupuesto,
    PeriodoPresupuestoTipo,
    Presupuesto,
    RenovacionPresupuesto,
)
from app.models.presupuesto_categoria import PresupuestoCategoria
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services.importacion.schemas import TransaccionCruda
from app.schemas.transaccion import InfoCuotas, TransaccionCreate, TransaccionUpdate
from app.services import (
    analisis_resumen_service,
    compromisos_service,
    cuotas_service,
    dashboard_service,
    gasto_filas,
    gastos_consulta_service,
    historial_service,
    pago_resumen_service,
    patrones_service,
    presupuesto_service,
    reintegro_service,
    transaccion_service,
)
from app.services.datos_motor_service import cargar_datos_motor
from app.services.definiciones_service import (
    cargar_contexto,
    condicion_gasto,
    condicion_ingreso,
    es_gasto,
    es_gasto_por_compra,
    es_ingreso,
    etiqueta_movimiento,
)
from app.services.importacion import persistencia_service
from app.utils.patrones import movimientos_elegibles
from tests.test_credito_1_cuota_resumen import (  # noqa: F401  (fixtures compartidas)
    _sqlite_compat,
    db,
    entorno,
)

CONFIRMADA = EstadoVerificacionTransaccion.CONFIRMADA
PENDIENTE = EstadoVerificacionTransaccion.PENDIENTE


@pytest.fixture
def e(db: Session, entorno):  # noqa: F811
    """El entorno de Manuel (Visa: cierra el 28, vence el 10) más otras categorías y una tarjeta en dólares."""
    u = entorno["usuario"]
    salud = Categoria(id=uuid4(), nombre="Salud", tipo=TipoCategoria.EGRESO, estado=EstadoCategoria.ACTIVA)
    otros = Categoria(id=uuid4(), nombre="Otros", tipo=TipoCategoria.EGRESO, estado=EstadoCategoria.ACTIVA)
    db.add_all([salud, otros])
    db.flush()
    farmacia = Subcategoria(id=uuid4(), categoria_id=salud.id, nombre="Farmacia")
    cafe = Subcategoria(id=uuid4(), categoria_id=entorno["cat_alim"].id, nombre="Café y snacks")
    usd = Billetera(
        id=uuid4(), usuario_id=u.id, nombre="Dólares", moneda=Moneda.USD, saldo_inicial=Decimal("5000"),
        saldo_actual=Decimal("5000"), fecha_saldo=date(2026, 1, 1), es_inversion=False, estado=EstadoBilletera.ACTIVA,
    )
    db.add_all([farmacia, cafe, usd])
    db.flush()
    visa_usd = TarjetaCredito(
        id=uuid4(), usuario_id=u.id, billetera_id=usd.id, nombre="Visa dólares", red=RedTarjeta.VISA, dia_cierre=28,
        dia_vencimiento=10, limite_credito=Decimal("9000"), moneda=Moneda.USD, estado=EstadoTarjeta.ACTIVA,
    )
    db.add(visa_usd)
    db.commit()
    return {**entorno, "salud": salud, "otros": otros, "farmacia": farmacia, "cafe": cafe, "usd": usd, "visa_usd": visa_usd}


def hoy_es(monkeypatch, dia: date) -> None:
    """Fija el día de hoy en todos los servicios que lo importaron por nombre."""
    import sys

    for nombre, modulo in list(sys.modules.items()):
        if nombre.startswith("app.") and hasattr(modulo, "hoy_argentina"):
            monkeypatch.setattr(modulo, "hoy_argentina", lambda: dia)


def comprar(db, e, dia, monto, desc="Coto", cuotas=1, cat=None, sub=None, usd=False, estado=CONFIRMADA, **extra):
    return transaccion_service.crear_transaccion(
        db,
        e["usuario"].id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO, monto=Decimal(monto), moneda=Moneda.USD if usd else Moneda.ARS, fecha=dia,
            descripcion=desc, categoria_id=(cat or e["cat_alim"]).id,
            subcategoria_id=(sub.id if sub else (None if cat else e["sub_super"].id)),
            metodo_pago=MetodoPago.CREDITO, billetera_id=(e["usd"] if usd else e["billetera"]).id,
            tarjeta_id=(e["visa_usd"] if usd else e["tarjeta"]).id, estado_verificacion=estado,
            info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, monto_total=Decimal(monto)), **extra,
        ),
    )


def hijas(db, compra):
    db.flush()
    return db.execute(
        select(Transaccion).join(Cuota, Cuota.transaccion_id == Transaccion.id)
        .where(Transaccion.grupo_cuotas_id == compra.grupo_cuotas_id).order_by(Cuota.numero_cuota)
    ).scalars().all()


def total(db, e, desde, hasta, hoy, moneda="ARS", ingreso=False) -> Decimal:
    """Total por SQL; exige que en memoria dé las mismas filas."""
    db.flush()
    u = e["usuario"].id
    cond, regla = (condicion_ingreso, es_ingreso) if ingreso else (condicion_gasto, es_gasto)
    por_sql = db.execute(select(Transaccion).where(cond(u, desde, hasta, moneda=moneda, hoy=hoy))).scalars().all()
    ctx = cargar_contexto(db, u, hoy=hoy)
    todas = db.execute(select(Transaccion).where(Transaccion.usuario_id == u)).scalars().all()
    en_memoria = {t.id for t in todas if desde <= t.fecha <= hasta and t.moneda.value == moneda and regla(t, ctx)}
    assert {t.id for t in por_sql} == en_memoria
    return sum((t.monto for t in por_sql), Decimal("0"))


ANIO = (date(2026, 1, 1), date(2027, 12, 31))


# --- Pasado, presente y futuro ------------------------------------------------------------------

@pytest.mark.parametrize("compra, vence", [
    (date(2026, 9, 5), date(2026, 10, 10)),   # entra en el resumen que cierra el 28/9
    (date(2026, 9, 28), date(2026, 10, 10)),  # el mismo día del cierre
    (date(2026, 9, 29), date(2026, 11, 10)),  # un día después del cierre: resumen siguiente
    (date(2026, 11, 30), date(2027, 1, 10)),  # cruza el año
    (date(2026, 12, 24), date(2027, 1, 10)),
    (date(2026, 2, 27), date(2026, 3, 10)),
])
@pytest.mark.parametrize("usd", [False, True])
def test_cuenta_una_sola_vez_y_cuando_vence(db, e, compra, vence, usd):
    comprar(db, e, compra, "1234.56", usd=usd)
    mon = "USD" if usd else "ARS"
    vto = db.execute(select(Cuota.fecha_vencimiento)).scalar_one()
    assert abs((vto - vence).days) <= 4  # el vencimiento puede correrse por fin de semana
    antes = date.fromordinal(vto.toordinal() - 1)
    assert total(db, e, *ANIO, hoy=compra, moneda=mon) == 0
    assert total(db, e, *ANIO, hoy=antes, moneda=mon) == 0
    assert total(db, e, *ANIO, hoy=vto, moneda=mon) == Decimal("1234.56")
    assert total(db, e, vto, vto, hoy=date(2027, 12, 31), moneda=mon) == Decimal("1234.56")
    assert total(db, e, compra, antes, hoy=date(2027, 12, 31), moneda=mon) == 0


def test_un_ano_de_compras_no_pierde_ni_duplica_nada(db, e):
    """Doce meses mezclando un pago y cuotas: la suma mes por mes es todo lo comprado."""
    comprado = Decimal("0")
    for mes in range(1, 13):
        for dia, monto, cuotas in ((3, "10000", 1), (17, "2500.50", 1), (28, "7300", 1), (15, "9000", 3)):
            comprar(db, e, date(2026, mes, dia), monto, desc=f"Compra {dia}", cuotas=cuotas)
            comprado += Decimal(monto)
    lejos = date(2027, 12, 31)
    por_mes = []
    for i in range(24):
        ini = date(2026 + i // 12, i % 12 + 1, 1)
        fin = date.fromordinal(date(2026 + (i + 1) // 12, (i + 1) % 12 + 1, 1).toordinal() - 1)
        por_mes.append(total(db, e, ini, fin, hoy=lejos))
    assert sum(por_mes) == comprado == total(db, e, *ANIO, hoy=lejos)
    assert por_mes[0] == 0  # lo comprado en enero vence en febrero
    # A mitad de año solo cuenta lo que ya venció
    assert 0 < total(db, e, *ANIO, hoy=date(2026, 7, 1)) < comprado


def test_pagar_antes_y_borrar_el_pago(db, e, monkeypatch):
    comprar(db, e, date(2026, 11, 3), "20000")
    comprar(db, e, date(2026, 11, 20), "5000", desc="Farmacity", sub=e["farmacia"], cat=e["salud"])
    hoy_es(monkeypatch, date(2026, 11, 30))
    pago = pago_resumen_service.pagar_resumen_tarjeta(
        db, e["usuario"].id, e["tarjeta"].id, fecha_pago=date(2026, 11, 30), billetera_id=e["billetera"].id,
        fecha_resumen=db.execute(select(Cuota.fecha_vencimiento)).scalars().first(),
    )
    nov = (date(2026, 11, 1), date(2026, 11, 30))
    assert total(db, e, *nov, hoy=date(2026, 11, 30)) == Decimal("25000")  # el pago no suma aparte
    assert total(db, e, date(2026, 12, 1), date(2026, 12, 31), hoy=date(2026, 12, 31)) == 0
    transaccion_service.eliminar_transaccion(db, e["usuario"].id, pago.id)
    assert total(db, e, *nov, hoy=date(2026, 11, 30)) == 0
    assert total(db, e, date(2026, 12, 1), date(2026, 12, 31), hoy=date(2026, 12, 31)) == Decimal("25000")


# --- Todos los módulos, el mismo número ------------------------------------------------------------

def test_todos_los_modulos_dicen_lo_mismo(db, e, monkeypatch):
    u, hoy = e["usuario"], date(2026, 12, 20)
    hoy_es(monkeypatch, hoy)
    comprar(db, e, date(2026, 11, 10), "30000")                    # vence 10/12: cuenta
    comprar(db, e, date(2026, 12, 5), "99000", desc="Jumbo")       # vence en enero: no cuenta
    comprar(db, e, date(2026, 10, 10), "12000", desc="Tele", cuotas=3)  # la cuota de diciembre: 4.000
    transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=Decimal("1500"), moneda=Moneda.ARS, fecha=date(2026, 12, 15),
        descripcion="Verdulería", categoria_id=e["cat_alim"].id, subcategoria_id=e["sub_super"].id,
        metodo_pago=MetodoPago.DEBITO, billetera_id=e["billetera"].id, estado_verificacion=CONFIRMADA))
    presu = Presupuesto(
        id=uuid4(), usuario_id=u.id, nombre="Súper", monto=Decimal("100000"), moneda=Moneda.ARS,
        periodo=PeriodoPresupuestoTipo.MENSUAL, renovacion=RenovacionPresupuesto.AUTOMATICA,
        estado=EstadoPresupuesto.ACTIVO, fecha_creacion=datetime.now(timezone.utc))
    db.add(presu)
    db.flush()
    db.add(PresupuestoCategoria(presupuesto_id=presu.id, categoria_id=e["cat_alim"].id))
    periodo = PeriodoPresupuesto(id=uuid4(), presupuesto_id=presu.id, fecha_inicio=date(2026, 12, 1),
                                 fecha_fin=date(2026, 12, 31), monto_limite=Decimal("100000"))
    db.add(periodo)
    db.commit()

    esperado, desde, hasta = Decimal("35500"), date(2026, 12, 1), date(2026, 12, 31)
    assert total(db, e, desde, hasta, hoy=hoy) == esperado
    movs = historial_service.listar_movimientos(db, u.id, fecha_desde=desde, fecha_hasta=hasta, hoy=hoy)
    assert movs.totales["ARS"].gastos == esperado
    assert presupuesto_service.uso_periodo(db, presu, periodo, hoy=hoy, usuario=u).mostrado == esperado
    assert gastos_consulta_service.calcular_gastos_periodo(db, u.id, desde, hasta)["ars"]["total"] == esperado
    assert gastos_consulta_service.calcular_gastos_periodo(
        db, u.id, desde, hasta, texto_descripcion="coto")["ars"]["total"] == Decimal("30000")
    drill = analisis_resumen_service.obtener_movimientos_drilldown(db, u, cantidad_ciclos=1, hoy=hoy)
    assert sum(Decimal(str(m["monto"])) for m in drill) == esperado
    filas = gasto_filas.filas_gasto(db, u.id, desde, hasta, hoy)
    assert sum(f.monto for f in filas) == esperado
    resumen = dashboard_service.get_dashboard_resumen(db, u)
    assert Decimal(str(resumen["balance"]["ars"]["egresos"])) == esperado


def test_no_es_cuota_ni_fijo_pero_si_variable(db, e, monkeypatch):
    u, hoy = e["usuario"], date(2026, 12, 20)
    hoy_es(monkeypatch, hoy)
    comprar(db, e, date(2026, 11, 10), "3000", desc="Café Martínez", sub=e["cafe"])
    comprar(db, e, date(2026, 10, 10), "12000", desc="Tele", cuotas=3)
    filas = gasto_filas.filas_gasto(db, u.id, date(2026, 12, 1), date(2026, 12, 31), hoy)
    assert {(f.monto, f.es_cuota) for f in filas} == {(Decimal("3000"), False), (Decimal("4000"), True)}

    def ver(naturaleza):
        return [(m["descripcion"], m["cuota_texto"]) for m in analisis_resumen_service.obtener_movimientos_drilldown(
            db, u, cantidad_ciclos=1, naturaleza=naturaleza, hoy=hoy)]

    assert ver("variables") == [("Café Martínez", None)]
    assert [c for _, c in ver("cuotas")] == ["3 cuotas"]
    assert ver("fijos") == []
    assert len(ver(None)) == 2


# --- Lo que se repite: por el día de la compra ---------------------------------------------------------

def test_lo_que_se_repite_se_busca_por_el_dia_de_la_compra(db, e, monkeypatch):
    """Una prepaga con tarjeta todos los 7: se detecta sola y deja de contar como gasto variable."""
    u, hoy = e["usuario"], date(2026, 12, 20)
    hoy_es(monkeypatch, hoy)
    compras = [comprar(db, e, date(2026, m, 7), "40000", desc="Swiss Medical", cat=e["salud"]) for m in range(5, 13)]
    db.commit()
    datos = cargar_datos_motor(db, u, hoy)
    elegibles = movimientos_elegibles(datos["txs"], datos["ctx"])
    assert {t.id for t in elegibles} == {c.id for c in compras}
    assert {t.fecha.day for t in elegibles} == {7}
    resumen = patrones_service.armar_lo_que_se_repite(db, u, hoy=hoy)
    fijos = [f for f in resumen.fijos if "swiss" in f.nombre.lower()]
    assert len(fijos) == 1 and fijos[0].dia_tipico == 7 and fijos[0].monto_mensual == Decimal("40000")


def test_un_fijo_con_tarjeta_no_se_suma_tambien_como_variable(db, e, monkeypatch):
    """Los fijos se detectan por la compra y el gasto suma por la cuota: tienen que reconocerse entre sí."""
    from app.services.definiciones_service import ids_con_su_cuota

    u, hoy = e["usuario"], date(2026, 12, 20)
    hoy_es(monkeypatch, hoy)
    fijo = [comprar(db, e, date(2026, m, 7), "40000", desc="Swiss Medical", cat=e["salud"]) for m in range(5, 12)]
    en_cuotas = comprar(db, e, date(2026, 5, 9), "9000", desc="Tele", cuotas=3)
    for m in range(5, 12):
        comprar(db, e, date(2026, m, 12), "1000", desc=f"Librería {m}")
    db.commit()
    ids = ids_con_su_cuota(db, u.id, {c.id for c in fijo} | {en_cuotas.id})
    assert ids == {c.id for c in fijo} | {hijas(db, c)[0].id for c in fijo} | {en_cuotas.id}
    assert ids_con_su_cuota(db, u.id, set()) == set()

    class Stream:
        moneda, transacciones_ids = "ARS", [c.id for c in fijo]

    con = compromisos_service.gastos_variables_por_ciclo(db, u, hoy=hoy, max_ciclos=3, streams_c=[Stream()])
    sin = compromisos_service.gastos_variables_por_ciclo(db, u, hoy=hoy, max_ciclos=3, streams_c=[])
    assert con == [Decimal("1000.00")] * 3
    assert sin == [Decimal("41000.00")] * 3


def test_es_gasto_por_compra(db, e):
    hoy = date(2026, 12, 20)
    una = comprar(db, e, date(2026, 12, 5), "100")
    tres = comprar(db, e, date(2026, 12, 5), "300", cuotas=3)
    sin_confirmar = comprar(db, e, date(2026, 12, 5), "100", estado=PENDIENTE)
    futura = comprar(db, e, date(2026, 12, 27), "100")
    ctx = cargar_contexto(db, e["usuario"].id, hoy=hoy)
    assert es_gasto_por_compra(una, ctx)
    for tx in (tres, sin_confirmar, futura, *hijas(db, una), *hijas(db, tres)):
        assert not es_gasto_por_compra(tx, ctx)


# --- Compras sin confirmar -----------------------------------------------------------------------------

@pytest.mark.parametrize("cuotas, primera", [(1, "9000"), (3, "3000")])
def test_sin_confirmar_no_cuenta_ni_cuando_vence(db, e, monkeypatch, cuotas, primera):
    u, vto = e["usuario"], date(2026, 12, 15)
    hoy_es(monkeypatch, vto)
    compra = comprar(db, e, date(2026, 11, 10), "9000", cuotas=cuotas, estado=PENDIENTE, origen=OrigenTransaccion.IA_WPP)
    assert total(db, e, *ANIO, hoy=vto) == 0
    movs = historial_service.listar_movimientos(db, u.id, fecha_hasta=vto, hoy=vto)
    assert [(m.etiqueta, m.cuenta_como) for m in movs.items] == [("Por confirmar", "nada")]
    assert movs.totales.get("ARS") is None or movs.totales["ARS"].gastos == 0
    assert [t.id for t in transaccion_service.obtener_pendientes_ia(db, u.id)] == [compra.id]
    transaccion_service.confirmar_transaccion_ia(db, u.id, compra.id)
    assert total(db, e, *ANIO, hoy=vto) == Decimal(primera)
    assert transaccion_service.obtener_pendientes_ia(db, u.id) == []
    ctx = cargar_contexto(db, u.id, hoy=vto)
    assert etiqueta_movimiento(hijas(db, compra)[0], ctx)[1] == "gasto"


def test_lo_anotado_por_whatsapp_no_queda_por_confirmar(db, e):
    comprar(db, e, date(2026, 11, 10), "9000", origen=OrigenTransaccion.IA_WPP)
    assert transaccion_service.obtener_pendientes_ia(db, e["usuario"].id) == []


def test_filtro_por_estado_usa_el_de_la_compra(db, e):
    u, hoy = e["usuario"], date(2026, 12, 15)
    comprar(db, e, date(2026, 11, 10), "1000", desc="Confirmada")
    comprar(db, e, date(2026, 11, 11), "2000", desc="Dudosa", estado=PENDIENTE)

    def ver(estado):
        r = historial_service.listar_movimientos(db, u.id, fecha_hasta=hoy, estado_verificacion=estado, hoy=hoy)
        return [m.titulo for m in r.items]

    assert ver("confirmada") == ["Confirmada"]
    assert ver("pendiente") == ["Dudosa"]
    assert sorted(ver(None)) == ["Confirmada", "Dudosa"]


# --- Editar: la compra y su cuota son una sola cosa ---------------------------------------------------------

def iguales(db, compra, desc, cat, sub):
    hija = hijas(db, compra)[0]
    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id)
    db.refresh(compra)
    assert (compra.descripcion, compra.categoria_id, compra.subcategoria_id) == (desc, cat.id, sub.id if sub else None)
    assert (hija.categoria_id, hija.subcategoria_id) == (cat.id, sub.id if sub else None)
    assert hija.descripcion == (f"{desc} (Cuota 1/1)" if desc else "Cuota 1/1")
    assert (grupo.descripcion or "") == desc


@pytest.mark.parametrize("desde_la_hija", [False, True])
@pytest.mark.parametrize("pagada", [False, True])
def test_editar_cambia_la_compra_y_su_cuota(db, e, monkeypatch, desde_la_hija, pagada):
    u = e["usuario"].id
    compra = comprar(db, e, date(2026, 11, 10), "9000", desc="Farmacty")
    if pagada:
        hoy_es(monkeypatch, date(2026, 11, 30))
        pago_resumen_service.pagar_resumen_tarjeta(
            db, u, e["tarjeta"].id, fecha_pago=date(2026, 11, 30), billetera_id=e["billetera"].id,
            fecha_resumen=db.execute(select(Cuota.fecha_vencimiento)).scalar_one())
    editada = hijas(db, compra)[0] if desde_la_hija else compra
    # Solo la categoría (lo que hace WhatsApp con "era farmacia")
    transaccion_service.actualizar_transaccion(
        db, u, editada.id, TransaccionUpdate(categoria_id=e["salud"].id, subcategoria_id=e["farmacia"].id))
    iguales(db, compra, "Farmacty", e["salud"], e["farmacia"])
    # Solo la descripción, también si viene con el agregado de la cuota
    texto = "Farmacity (Cuota 1/1)" if desde_la_hija else "Farmacity"
    transaccion_service.actualizar_transaccion(db, u, editada.id, TransaccionUpdate(descripcion=texto))
    iguales(db, compra, "Farmacity", e["salud"], e["farmacia"])
    transaccion_service.actualizar_transaccion(db, u, editada.id, TransaccionUpdate(descripcion=""))
    iguales(db, compra, "", e["salud"], e["farmacia"])


def test_editar_desde_el_detalle_ya_pagada(db, e, monkeypatch):
    u = e["usuario"].id
    compra = comprar(db, e, date(2026, 11, 10), "9000")
    hoy_es(monkeypatch, date(2026, 11, 30))
    pago_resumen_service.pagar_resumen_tarjeta(
        db, u, e["tarjeta"].id, fecha_pago=date(2026, 11, 30), billetera_id=e["billetera"].id,
        fecha_resumen=db.execute(select(Cuota.fecha_vencimiento)).scalar_one())
    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id)
    cuotas_service.actualizar_grupo(db, grupo, GrupoCuotasUpdate(categoria_id=e["salud"].id, subcategoria_id=e["farmacia"].id))
    iguales(db, compra, "Coto", e["salud"], e["farmacia"])


def test_editar_una_compra_en_cuotas(db, e):
    """En cuotas, corregir la compra cambia las que faltan; corregir una cuota cambia solo esa."""
    u = e["usuario"].id
    compra = comprar(db, e, date(2026, 11, 10), "9000", desc="Tele", cuotas=3)
    h1, h2, h3 = hijas(db, compra)
    db.execute(select(Cuota).where(Cuota.transaccion_id == h1.id)).scalar_one().pagada = True
    db.commit()
    transaccion_service.actualizar_transaccion(
        db, u, compra.id, TransaccionUpdate(categoria_id=e["salud"].id, subcategoria_id=None, descripcion="Tele LG"))
    assert [h.categoria_id for h in (h1, h2, h3)] == [e["cat_alim"].id, e["salud"].id, e["salud"].id]
    assert [h.descripcion for h in (h1, h2, h3)] == [f"Tele LG (Cuota {n}/3)" for n in (1, 2, 3)]
    transaccion_service.actualizar_transaccion(db, u, h3.id, TransaccionUpdate(categoria_id=e["otros"].id))
    db.refresh(compra)
    assert (h2.categoria_id, h3.categoria_id, compra.categoria_id) == (e["salud"].id, e["otros"].id, e["salud"].id)


def test_corregida_se_mueve_de_categoria_en_todos_lados(db, e, monkeypatch):
    u, hoy = e["usuario"], date(2026, 12, 20)
    hoy_es(monkeypatch, hoy)
    compra = comprar(db, e, date(2026, 11, 10), "9000", desc="Farmacity")
    transaccion_service.actualizar_transaccion(
        db, u.id, compra.id, TransaccionUpdate(categoria_id=e["salud"].id, subcategoria_id=e["farmacia"].id))
    rango = (u.id, date(2026, 12, 1), date(2026, 12, 31))
    assert gastos_consulta_service.calcular_gastos_periodo(db, *rango, categoria_id=e["salud"].id)["ars"]["total"] == 9000
    assert gastos_consulta_service.calcular_gastos_periodo(db, *rango, categoria_id=e["cat_alim"].id)["ars"]["total"] == 0


# --- Borrar ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("forma", ["compra", "hija", "cuota"])
@pytest.mark.parametrize("con_reintegro", [False, True])
def test_borrar_no_deja_restos(db, e, forma, con_reintegro):
    u = e["usuario"].id
    compra = comprar(db, e, date(2026, 11, 10), "9000")
    if con_reintegro:
        reintegro_service.registrar_o_actualizar_reintegro(
            db=db, usuario_id=u, transaccion_id=compra.id, monto=Decimal("1000"), recibido=True,
            fecha_recibido=date(2026, 11, 12))
    hija = hijas(db, compra)[0]
    if forma == "cuota":
        cuotas_service.eliminar_cuota_individual(db, u, hija.id)
    else:
        transaccion_service.eliminar_transaccion(db, u, (hija if forma == "hija" else compra).id)
    db.expire_all()
    for modelo in (Transaccion, Cuota, GrupoCuotas):
        assert db.execute(select(modelo)).scalars().all() == []


def test_borrar_ya_pagada_desde_la_cuota(db, e, monkeypatch):
    u = e["usuario"].id
    compra = comprar(db, e, date(2026, 11, 10), "9000")
    hoy_es(monkeypatch, date(2026, 11, 30))
    pago = pago_resumen_service.pagar_resumen_tarjeta(
        db, u, e["tarjeta"].id, fecha_pago=date(2026, 11, 30), billetera_id=e["billetera"].id,
        fecha_resumen=db.execute(select(Cuota.fecha_vencimiento)).scalar_one())
    cuotas_service.eliminar_cuota_individual(db, u, hijas(db, compra)[0].id)
    assert [t.id for t in db.execute(select(Transaccion)).scalars().all()] == [pago.id]


def test_borrar_una_cuota_de_varias_sigue_igual(db, e):
    compra = comprar(db, e, date(2026, 11, 10), "9000", cuotas=3)
    cuotas_service.eliminar_cuota_individual(db, e["usuario"].id, hijas(db, compra)[2].id)
    assert len(hijas(db, compra)) == 2


# --- Reintegros, resúmenes importados y suscripciones ------------------------------------------------------------

def test_reintegro_de_la_misma_compra(db, e):
    compra = comprar(db, e, date(2026, 11, 10), "10000")
    reintegro_service.registrar_o_actualizar_reintegro(
        db=db, usuario_id=e["usuario"].id, transaccion_id=compra.id, monto=Decimal("2500"), recibido=True,
        fecha_recibido=date(2026, 11, 12))
    assert total(db, e, *ANIO, hoy=date(2026, 11, 30)) == 0
    assert total(db, e, date(2026, 12, 1), date(2026, 12, 31), hoy=date(2026, 12, 31)) == Decimal("7500")


def test_resumen_importado_cuenta_una_vez_compras_y_devoluciones(db, e):
    u = e["usuario"]
    imp = ImportacionResumen(
        id=uuid4(), usuario_id=u.id, admin_id=u.id, tarjeta_id=e["tarjeta"].id, banco_detectado="galicia",
        nombre_archivo="r.pdf", estado=EstadoImportacion.PROCESANDO, total_detectadas=0, total_importadas=0,
        total_duplicadas=0)
    db.add(imp)
    db.commit()
    crudas = [
        TransaccionCruda(fecha=date(2026, 9, 3), descripcion="COTO CICSA", monto=Decimal("15000"), moneda="ARS",
                         categoria_id=e["cat_alim"].id),
        TransaccionCruda(fecha=date(2026, 9, 9), descripcion="DEVOLUCION ZARA", monto=Decimal("-4000"), moneda="ARS",
                         categoria_id=e["otros"].id),
    ]
    res = persistencia_service.importar_transacciones_resumen(
        db, u.id, e["tarjeta"].id, imp.id, e["billetera"].id, e["usd"].id, crudas)
    assert res["importadas"] == 2
    lejos = date(2027, 12, 31)
    assert total(db, e, *ANIO, hoy=lejos) == Decimal("15000")
    assert total(db, e, *ANIO, hoy=lejos, ingreso=True) == Decimal("4000")
    movs = historial_service.listar_movimientos(db, u.id, hoy=lejos)
    assert movs.totales["ARS"].ingresos == Decimal("4000")
    assert len(movs.items) == 2


def test_el_padre_nunca_se_ve_ni_se_cuenta(db, e):
    hoy = date(2027, 6, 1)
    for i, cuotas in enumerate((1, 1, 3, 1, 6)):
        comprar(db, e, date(2026, 5 + i, 10), "6000", desc=f"C{i}", cuotas=cuotas)
    movs = historial_service.listar_movimientos(db, e["usuario"].id, hoy=hoy, limit=200)
    assert len(movs.items) == 1 + 1 + 3 + 1 + 6
    assert movs.totales["ARS"].gastos == Decimal("30000")
    assert all("(Cuota 1/1)" not in m.titulo and "(Cuota 1/1)" not in m.descripcion for m in movs.items)


# --- La compra se ve desde el día que se hace, sin sumar hasta que cuenta ----------------------------------------

def _filas(db, e, hoy, desde=None, hasta=None, **k):
    return historial_service.listar_movimientos(
        db, e["usuario"].id, fecha_desde=desde, fecha_hasta=hasta, hoy=hoy, **k)


NOV = (date(2026, 11, 1), date(2026, 11, 30))
DIC = (date(2026, 12, 1), date(2026, 12, 31))


def test_se_ve_el_dia_de_la_compra_sin_sumar_y_despues_el_dia_que_cuenta(db, e):
    comprar(db, e, date(2026, 11, 10), "9000", desc="Zapatillas")
    hoy = date(2026, 11, 12)
    r = _filas(db, e, hoy, *NOV)
    assert [(m.titulo, m.fecha, m.cuenta_como, m.etiqueta) for m in r.items] == [
        ("Zapatillas", date(2026, 11, 10), "nada", "Compra con tarjeta")]
    vence = r.items[0].cuenta_el
    assert vence > hoy and r.items[0].aclaracion == f"Cuenta el {vence.day}/{vence:%m}"
    assert r.totales["ARS"].gastos == 0
    # En el mes que viene todavía no hay nada, y sin fechas hay una sola fila
    assert not _filas(db, e, hoy, *DIC).items and not _filas(db, e, hoy, *DIC).proximos
    todo = _filas(db, e, hoy)
    assert len(todo.items) + len(todo.proximos) == 1

    # Llegó el vencimiento: se ve ese día, suma una vez y dice de qué día es la compra
    r = _filas(db, e, vence, *DIC)
    assert [(m.fecha, m.cuenta_como, m.cuenta_el, m.fecha_compra) for m in r.items] == [
        (vence, "gasto", None, date(2026, 11, 10))]
    assert r.totales["ARS"].gastos == Decimal("9000")
    assert not _filas(db, e, vence, *NOV).items


def test_pagada_antes_se_ve_el_dia_del_pago(db, e, monkeypatch):
    comprar(db, e, date(2026, 11, 10), "9000")
    pago = date(2026, 11, 30)
    hoy_es(monkeypatch, pago)
    pago_resumen_service.pagar_resumen_tarjeta(
        db, e["usuario"].id, e["tarjeta"].id, fecha_pago=pago, billetera_id=e["billetera"].id,
        fecha_resumen=db.execute(select(Cuota.fecha_vencimiento)).scalar_one())
    compras = [m for m in _filas(db, e, pago, *NOV).items if m.grupo_cuotas_id]
    assert [(m.fecha, m.cuenta_como, m.cuenta_el, m.fecha_compra) for m in compras] == [
        (pago, "gasto", None, date(2026, 11, 10))]


@pytest.mark.parametrize("filtro", ["busqueda", "categoria_id", "billetera_id", "tipo", "moneda"])
def test_se_encuentra_con_los_filtros(db, e, filtro):
    # SQLite no trae la función translate que usa la búsqueda sin acentos
    db.connection().connection.create_function(
        "translate", 3, lambda x, de, a: None if x is None else str(x).translate(str.maketrans(de, a)))
    comprar(db, e, date(2026, 11, 10), "9000", desc="Zapatillas")
    valor = {"busqueda": "zapat", "categoria_id": e["cat_alim"].id, "billetera_id": e["billetera"].id,
             "tipo": "egreso", "moneda": "ARS"}[filtro]
    assert len(_filas(db, e, date(2026, 11, 12), *NOV, **{filtro: valor}).items) == 1


def test_un_pago_a_futuro_y_varias_cuotas_no_cambian(db, e):
    comprar(db, e, date(2026, 11, 10), "9000", desc="Tele", cuotas=3)
    comprar(db, e, date(2026, 11, 20), "5000", desc="Futura")
    r = _filas(db, e, date(2026, 11, 12))
    assert not r.items
    assert {m.etiqueta for m in r.proximos} == {"Programado"}
    assert all(m.cuenta_el is None for m in r.proximos)


def test_sin_confirmar_se_ve_por_confirmar(db, e):
    compra = comprar(db, e, date(2026, 11, 10), "9000")
    compra.estado_verificacion = EstadoVerificacionTransaccion.PENDIENTE
    db.commit()
    fila = _filas(db, e, date(2026, 11, 12), *NOV).items[0]
    assert (fila.fecha, fila.etiqueta, fila.cuenta_como) == (date(2026, 11, 10), "Por confirmar", "nada")
    assert fila.aclaracion == "Falta confirmarlo"


def test_reintegro_con_tarjeta_no_resta_hasta_que_cuenta(db, e):
    compra = comprar(db, e, date(2026, 11, 10), "10000")
    reintegro_service.registrar_o_actualizar_reintegro(
        db=db, usuario_id=e["usuario"].id, transaccion_id=compra.id, monto=Decimal("2500"), recibido=True,
        fecha_recibido=date(2026, 11, 12))
    for hoy in (date(2026, 11, 12), date(2026, 11, 30)):
        r = _filas(db, e, hoy)
        assert len(r.items) == 2 and r.totales["ARS"].gastos == 0
        assert {m.cuenta_como for m in r.items} == {"nada"}
    assert _filas(db, e, date(2026, 12, 31), *DIC).totales["ARS"].gastos == Decimal("7500")


def test_inicio_muestra_la_compra_de_hoy_sin_sumarla(db, e, monkeypatch):
    comprar(db, e, date(2026, 11, 10), "9000", desc="Zapatillas")
    hoy_es(monkeypatch, date(2026, 11, 12))
    r = dashboard_service.get_dashboard_resumen(db, e["usuario"])
    ultimos = [m for m in r["ultimos_movimientos"] if m["titulo"] == "Zapatillas"]
    assert len(ultimos) == 1
    assert ultimos[0]["fecha"] == "2026-11-10" and ultimos[0]["cuenta_el"] and ultimos[0]["cuenta_como"] == "nada"
    assert r["balance"]["ars"]["egresos"] == 0


# --- Importar el resumen dos veces ---------------------------------------------------------------------------------

def test_importar_dos_veces_no_duplica_y_dos_compras_iguales_son_dos(db, e):
    u = e["usuario"]

    def importar():
        imp = ImportacionResumen(
            id=uuid4(), usuario_id=u.id, admin_id=u.id, tarjeta_id=e["tarjeta"].id, banco_detectado="galicia",
            nombre_archivo="r.pdf", estado=EstadoImportacion.PROCESANDO, total_detectadas=0, total_importadas=0,
            total_duplicadas=0)
        db.add(imp)
        db.commit()
        cafe = dict(fecha=date(2026, 9, 9), descripcion="CAFE", monto=Decimal("4000"), moneda="ARS",
                    categoria_id=e["otros"].id)
        return persistencia_service.importar_transacciones_resumen(
            db, u.id, e["tarjeta"].id, imp.id, e["billetera"].id, e["usd"].id, [
                TransaccionCruda(**cafe), TransaccionCruda(**cafe),
                TransaccionCruda(**{**cafe, "monto": Decimal("-4000")}),
                TransaccionCruda(**{**cafe, "descripcion": "TELE", "cuota_actual": 3, "cuota_total": 3})])

    r1, r2 = importar(), importar()
    assert (r1["importadas"], r1["duplicadas"]) == (4, 0)
    assert (r2["importadas"], r2["duplicadas"]) == (0, 4)
    cafes = [t for t in db.execute(select(Transaccion).where(Transaccion.es_cuota_hija.is_(True))).scalars()
             if t.descripcion.startswith("CAFE")]
    assert len(cafes) == 3 and all(t.import_hash for t in cafes)


# --- ¿Me lo puedo permitir? ----------------------------------------------------------------------------------------

def _permitirse_con_super_mensual(db, e, metodo, heladera=None):
    """Cobra $1.000.000 y gasta $410.000 de súper por mes; mira el 15/12 una compra de $900.000 en 3 cuotas."""
    from app.services.permitirse_service import recolectar, resolver_consulta

    u, hoy = e["usuario"], date(2026, 12, 15)
    sueldo = Categoria(id=uuid4(), nombre="Sueldo", tipo=TipoCategoria.INGRESO, estado=EstadoCategoria.ACTIVA)
    db.add(sueldo)
    e["usd"].saldo_inicial = e["usd"].saldo_actual = Decimal("0")  # sin dólares no hace falta la cotización
    db.flush()
    base = dict(moneda=Moneda.ARS, billetera_id=e["billetera"].id)
    for mes in range(5, 13):
        transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(
            tipo=TipoTransaccion.INGRESO, monto=Decimal("1000000"), fecha=date(2026, mes, 1), descripcion="Sueldo",
            categoria_id=sueldo.id, metodo_pago=MetodoPago.TRANSFERENCIA, **base))
        if metodo == "debito":
            transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(
                tipo=TipoTransaccion.EGRESO, monto=Decimal("410000"), fecha=date(2026, mes, 10), descripcion="Coto",
                categoria_id=e["cat_alim"].id, metodo_pago=MetodoPago.DEBITO, **base))
        else:
            comprar(db, e, date(2026, mes - 1, 15), "410000")
    if metodo == "credito":
        comprar(db, e, date(2026, 12, 12), "410000")
        for c in db.execute(select(Cuota)).scalars():
            c.pagada = c.fecha_vencimiento <= hoy
    if heladera:
        comprar(db, e, date(2026, 12, 14), heladera, desc="Heladera")
    db.commit()
    datos = recolectar(db, u, hoy=hoy)
    return datos, resolver_consulta(db, u, datos, Decimal("900000"), "cuotas", 3, False, None, hoy, "ARS")


@pytest.mark.parametrize("metodo", ["debito", "credito"])
def test_permitirse_da_lo_mismo_con_debito_que_con_tarjeta_en_un_pago(db, e, metodo):
    datos, r = _permitirse_con_super_mensual(db, e, metodo)
    assert datos.margenes[:3] == [Decimal("590000.00")] * 3
    assert r["resultado"] == "bien" and r["linea_peso_cuotas"] is None


def test_permitirse_descuenta_lo_que_pasa_del_gasto_de_siempre(db, e):
    datos, _ = _permitirse_con_super_mensual(db, e, "credito", heladera="800000")
    assert datos.margenes[:2] == [Decimal("-210000.00"), Decimal("590000.00")]


def test_analisis_por_naturaleza_separa_un_pago_de_cuotas(db, e):
    from app.services.analisis_ciclos_service import aplicar_filtros_extra

    comprar(db, e, date(2026, 11, 5), "80000")
    comprar(db, e, date(2026, 11, 5), "60000", cuotas=3)
    hoy = date(2026, 12, 20)

    def montos(nat):
        cond = aplicar_filtros_extra(condicion_gasto(e["usuario"].id, *DIC, hoy=hoy), naturaleza=nat)
        return [t.monto for t in db.execute(select(Transaccion).where(cond)).scalars()]

    assert montos("cuotas") == [Decimal("20000")] and montos("variables") == [Decimal("80000")]


def test_prepagar_una_compra_en_un_pago_cuenta_una_sola_vez(db, e, monkeypatch):
    compra = comprar(db, e, date(2026, 12, 5), "30000")
    hoy_es(monkeypatch, date(2026, 12, 20))
    cuotas_service.prepagar_grupo(db, compra.grupo_cuotas_id, e["usuario"].id, e["billetera"].id)

    def gastado(desde, hasta, hoy):
        cond = condicion_gasto(e["usuario"].id, desde, hasta, hoy=hoy)
        return sum(t.monto for t in db.execute(select(Transaccion).where(cond)).scalars())

    assert gastado(*DIC, date(2026, 12, 20)) == Decimal("30000")
    assert gastado(date(2026, 12, 1), date(2027, 1, 31), date(2027, 1, 31)) == Decimal("30000")
