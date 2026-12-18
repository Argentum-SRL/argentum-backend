"""
7.1 T4b — Deudas en Análisis (línea propia y proyección), presupuestos, consejos (deuda cara y
peso de las cuotas), ¿me lo puedo permitir?, historial del perdón y exportar mis datos.

Escenario base (hoy 17/12/2026, ciclo del 01/12 al 31/12): Banco Nación, $ 1.000.000 en 12 cuotas
recibido el 25/10 en Galicia (tasa del BCRA 66%, estimada); la cuota 1 salió el 25/11. A Pedro
le prestaste $ 30.000 el 3/12 y te devolvió $ 10.000 el 10/12. A Luis le prestaste $ 5.000 el
5/12 y se lo perdonaste el 15/12. Juan te prestó $ 50.000 sin cuenta y quedaron en el 28/12.
"""
from __future__ import annotations

import csv
import dataclasses
import io
import zipfile
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from app.models.tasa_entidad import TasaEntidad
from app.models.transaccion import Transaccion
from app.services import permitirse_service
from app.services.analisis_deudas import ACLARACION_DEUDAS, lineas_deudas
from app.services.analisis_proyeccion_service import obtener_proyeccion_compromisos
from app.services.analisis_resumen_service import obtener_resumen_analisis, obtener_resumen_con_deudas
from app.services.consejos_deudas import (
    DeudaConTasaDato,
    esta_ahorrando,
    evaluar_deuda_cara,
    evaluar_peso_cuotas,
)
from app.services.consejos_extra_datos import _datos_deudas
from app.services.consejos_reglas import NUMERO_CATALOGO, Consejo, ordenar
from app.services.deudas import vinculos
from app.services.deudas.altas import crear_deuda_persona, crear_prestamo
from app.services.deudas.calculo import plan_prestamo
from app.services.deudas.pagos import marcar_no_pagada, registrar_pago
from app.services.deudas.perdon import perdonar
from app.services.deudas.te_deben import prestar
from app.services.exportacion_datos_service import exportar_zip
from app.services.historial_service import listar_movimientos
from app.services.permitirse_evaluacion import linea_peso_cuotas
from app.services.tasas_service import FUENTE_PF_BCRA
from app.utils.fecha import TZ_ARGENTINA
from tests.deudas.ayuda_debes import banco_intereses, cuenta_libre, tasa_bcra
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal
PLAN = plan_prestamo(D("1000000"), 12, D("66"), date(2026, 11, 25))


def _base(db, monkeypatch):
    fijar_hoy(monkeypatch, HOY)
    u = crear_usuario(db)
    galicia = cuenta_libre(db, u, "Galicia")
    banco_intereses(db)
    categorias(db)
    tasa_bcra(db, "66", HOY)
    prestamo = crear_prestamo(
        db, u, nombre="Banco Nación", monto="1000000", cuotas=12, billetera_id=galicia.id,
        fecha=date(2026, 10, 25), hoy=HOY,
    )
    pedro = prestar(db, u, nombre="Pedro", monto="30000", billetera_id=galicia.id,
                    fecha=date(2026, 12, 3), hoy=HOY)
    registrar_pago(db, pedro, monto="10000", fecha=date(2026, 12, 10), hoy=HOY)
    luis = prestar(db, u, nombre="Luis", monto="5000", billetera_id=galicia.id,
                   fecha=date(2026, 12, 5), hoy=HOY)
    perdonar(db, luis, fecha=date(2026, 12, 15), hoy=HOY)
    crear_deuda_persona(db, u, nombre="Juan", monto="50000", fecha=date(2026, 12, 1),
                        fecha_acordada=date(2026, 12, 28), hoy=HOY)
    db.commit()
    return u, galicia, prestamo


def _lineas(res):
    return [(ln["etiqueta"], D(str(ln["monto"])), ln["cantidad_movimientos"]) for ln in res["lineas"]]


def test_n1_analisis_linea_propia_con_signo(sdb, monkeypatch):
    """N1: prestar y devolver restan, que te presten o te devuelvan suma; el perdón no aparece."""
    u, galicia, _ = _base(sdb, monkeypatch)
    res = lineas_deudas(sdb, u.id, date(2026, 10, 1), HOY, "solo_ars")
    assert _lineas(res) == [
        ("Prestaste", D("-35000"), 2),
        ("Te devolvieron", D("10000"), 1),
        ("Te prestaron", D("1000000"), 1),
        ("Devolviste", -PLAN[0].capital, 1),
    ]
    assert D(str(res["neto"])) == D("975000") - PLAN[0].capital
    assert res["aclaracion"] == ACLARACION_DEUDAS
    # Diciembre: lo prestado y lo devuelto por Pedro; nada del préstamo.
    dic = lineas_deudas(sdb, u.id, date(2026, 12, 1), HOY, "solo_ars")
    assert _lineas(dic) == [("Prestaste", D("-35000"), 2), ("Te devolvieron", D("10000"), 1)]
    # Otra cuenta, vista solo de gastos o en dólares: nada.
    assert lineas_deudas(sdb, u.id, date(2026, 10, 1), HOY, "solo_ars", billetera_id=uuid4()) is None
    assert lineas_deudas(sdb, u.id, date(2026, 10, 1), HOY, "solo_ars", solo_gastos=True) is None
    assert lineas_deudas(sdb, u.id, date(2026, 10, 1), HOY, "solo_usd") is None
    assert lineas_deudas(sdb, u.id, date(2026, 10, 1), HOY, "solo_ars", billetera_id=galicia.id) == res


def test_n2_analisis_resumen_no_toca_los_totales(sdb, monkeypatch):
    """N2: la línea de deudas viene aparte; los totales y las categorías quedan igual."""
    u, _galicia, _ = _base(sdb, monkeypatch)
    sin = obtener_resumen_analisis(sdb, u, cantidad_ciclos=3, hoy=HOY)
    con = obtener_resumen_con_deudas(sdb, u, cantidad_ciclos=3, hoy=HOY)
    assert "deudas" not in sin
    assert {k: v for k, v in con.items() if k != "deudas"} == sin
    periodo = sin["periodo_seleccionado"]
    assert con["deudas"] == lineas_deudas(
        sdb, u.id, date.fromisoformat(periodo["fecha_inicio"]),
        date.fromisoformat(periodo["fecha_fin"]), "solo_ars",
    )
    # El gasto del período es el costo de la cuota y lo perdonado a Luis; nada de prestar.
    nombres = {c["categoria_nombre"]: D(str(c["monto"])) for c in sin["desglose_categorias"]}
    assert nombres == {"Banco": PLAN[0].costo, "Otros": D("5000")}
    filtrado = obtener_resumen_con_deudas(
        sdb, u, cantidad_ciclos=3, hoy=HOY, naturaleza="variables",
    )
    assert filtrado["deudas"] is None


def test_n3_proyeccion_suma_las_cuotas_de_los_prestamos(sdb, monkeypatch):
    """N3: cada ciclo suma la cuota del préstamo; el plan entra en los planes activos."""
    u, galicia, prestamo = _base(sdb, monkeypatch)
    res = obtener_proyeccion_compromisos(sdb, u, meses=3, hoy=HOY)
    serie = res["serie_mensual"]
    assert [D(str(s["monto_deudas"])) for s in serie] == [PLAN[1].total, PLAN[2].total, PLAN[3].total]
    assert [s["monto_cuotas"] for s in serie] == [s["monto_deudas"] for s in serie]
    assert [s["cantidad_cuotas"] for s in serie] == [1, 1, 1]
    total = PLAN[1].total + PLAN[2].total + PLAN[3].total
    assert D(str(res["kpis"]["total_deudas_ventana"])) == total
    assert D(str(res["totales_serie"]["monto_deudas"])) == total
    [plan] = res["planes_activos"]
    assert (plan["id"], plan["nombre"], plan["tarjeta_nombre"], plan["es_deuda"]) == (
        str(prestamo.id), "Banco Nación", "Galicia", True,
    )
    assert (plan["cuotas_restantes"], plan["cantidad_cuotas"], plan["ultimo_vencimiento"]) == (
        11, 12, "2027-10-25",
    )
    assert D(str(plan["saldo_pendiente"])) == sum((c.total for c in PLAN[1:]), D("0"))
    # Con filtro de tarjeta no entra; con otra cuenta tampoco.
    assert obtener_proyeccion_compromisos(sdb, u, meses=3, hoy=HOY, tarjeta_id=uuid4())["planes_activos"] == []
    otra = obtener_proyeccion_compromisos(sdb, u, meses=3, hoy=HOY, billetera_id=uuid4())
    assert otra["kpis"]["total_deudas_ventana"] == 0.0
    # Una cuota atrasada va al ciclo de hoy.
    marcar_no_pagada(sdb, prestamo, 1, HOY)
    sdb.commit()
    atraso = obtener_proyeccion_compromisos(sdb, u, meses=3, hoy=HOY, billetera_id=galicia.id)
    assert D(str(atraso["serie_mensual"][0]["monto_deudas"])) == PLAN[0].total + PLAN[1].total


def test_n4_historial_muestra_el_perdon_una_sola_vez(sdb, monkeypatch):
    """N4: del perdón se ve lo perdonado; el cierre solo en el historial de la cuenta."""
    u, galicia, _ = _base(sdb, monkeypatch)
    general = [m.descripcion for m in listar_movimientos(sdb, u.id, hoy=HOY).items]
    assert "Le perdonaste a Luis lo que te debía" in general
    assert "Cierre de lo que te debía Luis" not in general
    assert "Te devolvió Pedro" in general
    cuenta = [
        m.descripcion
        for m in listar_movimientos(sdb, u.id, modo="billetera", billetera_id=galicia.id, hoy=HOY).items
    ]
    assert {"Le perdonaste a Luis lo que te debía", "Cierre de lo que te debía Luis"} <= set(cuenta)


def test_n5_el_costo_y_el_perdon_avisan_del_presupuesto(sdb, monkeypatch):
    """N5: el costo de una cuota y lo perdonado pasan por el presupuesto; la parte de la deuda no."""
    llamadas = []
    monkeypatch.setattr(
        vinculos, "registrar_impacto_presupuesto",
        lambda db, tx, commit=True: llamadas.append((tx.rol_deuda, tx.fecha, commit)),
    )
    _base(sdb, monkeypatch)
    assert llamadas == [
        ("costo", date(2026, 11, 25), False),
        ("perdon", date(2026, 12, 15), False),
    ]


def _deuda(tipo="prestamo", tna="66", saldo="900000", estimado=True, nombre="Banco Nación"):
    return DeudaConTasaDato(
        deuda_id=f"id-{nombre}", tipo=tipo, nombre=nombre, tna=D(tna),
        es_estimado=estimado, saldo=D(saldo),
    )


def test_n6_consejo_deuda_cara_antes_que_ahorro():
    """N6: la deuda que cuesta mucho más que un plazo fijo va antes que seguir ahorrando."""
    c = evaluar_deuda_cara([_deuda(), _deuda("descubierto", "70", "50000", nombre="Galicia")], D("30"), True)
    assert (c.tipo, c.clave, c.moneda) == ("deuda_cara", "deuda_cara/id-Galicia", "ARS")
    assert c.texto == (
        "El descubierto de Galicia cuesta unos 85% por año (estimado) y un plazo fijo rinde hasta 30%. "
        "Antes de sumar a tus ahorros, conviene achicar esa deuda, sin tocar lo que guardás para imprevistos."
    )
    solo = evaluar_deuda_cara([_deuda(estimado=False)], D("30"), True)
    assert solo.texto.startswith("Tu préstamo de Banco Nación cuesta unos 80% por año y un plazo")
    assert evaluar_deuda_cara([_deuda()], None, True) is None
    assert evaluar_deuda_cara([_deuda()], D("30"), False) is None
    assert evaluar_deuda_cara([_deuda(tna="30")], D("30"), True) is None
    assert evaluar_deuda_cara([_deuda("persona")], D("30"), True) is None
    assert esta_ahorrando(D("0"), D("0"), D("1")) and not esta_ahorrando(D("0"), D("0"), D("0"))


def test_n7_consejo_peso_de_las_cuotas():
    """N7: todas las cuotas del mes que viene pasan del 35% de lo que entra."""
    [c] = evaluar_peso_cuotas({"ARS": D("400000")}, {"ARS": D("1000000")}, date(2027, 1, 1))
    assert (c.tipo, c.clave, c.valores["pct"]) == ("peso_cuotas", "peso_cuotas/ARS/2027-01-01", 40)
    assert c.texto == (
        "El mes que viene pagás $400.000 en cuotas: el 40% de lo que te entra. "
        "Lo recomendable es no pasar del 35%: antes de sumar otra cuota, esperá a que se libere alguna."
    )
    assert evaluar_peso_cuotas({"ARS": D("300000")}, {"ARS": D("1000000")}, date(2027, 1, 1)) == []
    assert evaluar_peso_cuotas({"ARS": D("400000")}, {}, date(2027, 1, 1)) == []
    assert (NUMERO_CATALOGO["deuda_cara"], NUMERO_CATALOGO["peso_cuotas"]) == (16, 17)
    hormiga = Consejo(tipo="hormiga", clave="h", moneda="ARS", texto="x", ahorro=D("100000"))
    cara = evaluar_deuda_cara([_deuda()], D("30"), True)
    assert [x.tipo for x in ordenar([hormiga, cara], [], None)] == ["deuda_cara", "hormiga"]
    assert [x.tipo for x in ordenar([hormiga, c], [5], None)] == ["peso_cuotas", "hormiga"]


def test_n8_datos_de_deudas_para_los_consejos(sdb, monkeypatch):
    """N8: lo que debés con tasa, el mejor plazo fijo de 30 días y las cuotas del próximo ciclo."""
    u, _galicia, prestamo = _base(sdb, monkeypatch)
    for tna, dias in (("29", 3), ("31", 10), ("45", 40)):
        dia = date.fromordinal(HOY.toordinal() - dias)
        sdb.add(TasaEntidad(
            fuente=FUENTE_PF_BCRA, clave=f"pf/{tna}", tna=D(tna), fecha_dato=dia,
            fecha_consulta=datetime.combine(dia, time(10, 0), tzinfo=TZ_ARGENTINA),
        ))
    sdb.commit()
    datos = _datos_deudas(sdb, u, HOY, date(2027, 1, 1), date(2027, 1, 31))
    [d] = datos.deudas
    assert (d.deuda_id, d.tipo, d.tna, d.es_estimado) == (str(prestamo.id), "prestamo", D("66"), True)
    assert d.saldo == D("1000000") - PLAN[0].capital
    assert datos.tasa_plazo_fijo == D("31")
    assert datos.cuotas_prestamos_proximas == {"ARS": PLAN[2].total}
    assert datos.apartados_ahorro == D("0")


def test_n9_permitirse_avisa_el_peso_de_las_cuotas(sdb, monkeypatch):
    """N9: con la compra, las cuotas del mes que viene contra lo que entra (desde el 35%)."""
    assert linea_peso_cuotas(D("300000"), D("100000"), D("1000000")) == (
        "Con esta compra, las cuotas del mes que viene serían el 40% de lo que te entra. "
        "Lo recomendable es no pasar del 35%."
    )
    assert linea_peso_cuotas(D("200000"), D("100000"), D("1000000")) is None
    assert linea_peso_cuotas(D("900000"), D("100000"), None) is None
    u, _galicia, _ = _base(sdb, monkeypatch)
    datos = dataclasses.replace(permitirse_service.recolectar(sdb, u, hoy=HOY), ingreso=D("600000"))
    res = permitirse_service.resolver_consulta(sdb, u, datos, D("1200000"), "cuotas", 12, hoy=HOY)
    pct = ((PLAN[2].total + D("100000")) * 100 / D("600000")).quantize(D("1"), rounding=ROUND_HALF_UP)
    assert res["linea_peso_cuotas"] == (
        f"Con esta compra, las cuotas del mes que viene serían el {pct}% de lo que te entra. "
        "Lo recomendable es no pasar del 35%."
    )
    contado = permitirse_service.resolver_consulta(sdb, u, datos, D("1200000"), "contado", 1, hoy=HOY)
    assert contado["linea_peso_cuotas"] is None


def _csv(zf, nombre):
    texto = zf.read(nombre).decode("utf-8-sig")
    return list(csv.reader(io.StringIO(texto), delimiter=";"))


def test_n10_exportar_mis_datos_trae_las_deudas(sdb, monkeypatch):
    """N10: deudas.csv con lo que falta hoy y movimientos_deudas.csv con lo ya ocurrido."""
    u, _galicia, _ = _base(sdb, monkeypatch)
    with zipfile.ZipFile(io.BytesIO(exportar_zip(sdb, u.id, HOY))) as zf:
        nombres = zf.namelist()
        deudas = _csv(zf, "deudas.csv")
        movs = _csv(zf, "movimientos_deudas.csv")
    assert nombres.index("deudas.csv") == nombres.index("movimientos_metas.csv") + 1
    assert nombres.index("movimientos_deudas.csv") == nombres.index("deudas.csv") + 1
    falta = f"{D('1000000') - PLAN[0].capital:.2f}".replace(".", ",")
    assert deudas[1] == [
        "Banco Nación", "Debés", "Préstamo", "ARS", "1000000,00", "12", "66,00", "Sí", falta,
        "Activa", "Galicia", "25/10/2026", "",
    ]
    por_nombre = {fila[0]: fila for fila in deudas[1:]}
    assert (por_nombre["Pedro"][1], por_nombre["Pedro"][8], por_nombre["Pedro"][9]) == ("Te deben", "20000,00", "Activa")
    assert (por_nombre["Luis"][8], por_nombre["Luis"][9], por_nombre["Luis"][12]) == ("0,00", "Perdonada", "15/12/2026")
    assert (por_nombre["Juan"][10], por_nombre["Juan"][6]) == ("", "")
    assert movs[0] == ["Fecha", "Deuda", "Movimiento", "Monto", "Costo", "Cuota", "Nota"]
    cuota1 = [f for f in movs[1:] if f[1] == "Banco Nación" and f[2] == "Devolviste"]
    assert [f[0] for f in cuota1] == ["25/11/2026"]
    assert cuota1[0][3:6] == [
        f"{PLAN[0].capital:.2f}".replace(".", ","), f"{PLAN[0].costo:.2f}".replace(".", ","), "1",
    ]
    assert ["15/12/2026", "Luis", "Perdonaste", "5000,00", "0,00", "", "Perdonada"] in movs
    assert all(date(int(f[0][6:]), int(f[0][3:5]), int(f[0][:2])) <= HOY for f in movs[1:])
    assert sdb.query(Transaccion).filter(Transaccion.fecha > HOY).count() > 0
