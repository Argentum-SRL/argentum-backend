# -*- coding: utf-8 -*-
"""
Compras en dólares con tarjeta que se pagan con pesos (28/12/2026).

Regla: pagadas con pesos cuentan en pesos por lo que costaron, en su categoría, y conservan los dólares.
Pagadas con dólares propios no cambian. La deuda sigue siempre en dólares.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import random
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.categoria import Categoria
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.importacion import EstadoImportacion, ImportacionResumen
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.routers.grupos_cuotas import mapear_grupo_resumen
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    cuotas_service,
    gasto_en_pesos_service,
    historial_service,
    pago_resumen_service,
    reintegro_service,
    transaccion_service,
)
from app.services.importacion import persistencia_service
from app.services.importacion.schemas import TransaccionCruda
from app.utils.cuotas import monto_efectivo_cuota
from tests.reloj import fijar_hoy
from tests.test_pago_parcial_un_pago import DICIEMBRE, LEJOS, NOVIEMBRE, OCTUBRE, Vida
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    ANIO,
    _sqlite_compat,
    db,
    e,
    entorno,
    total,
)

ARS, USD = Moneda.ARS, Moneda.USD


@pytest.fixture(autouse=True)
def _varios_saldos(_sqlite_compat, db, monkeypatch):  # noqa: F811
    """SQLite arma completo un índice que en Postgres solo mira los saldos activos."""
    db.execute(text("DROP INDEX uq_saldos_arrastrados_tarjeta_resumen_moneda_activo"))
    db.commit()
    fijar_hoy(monkeypatch, LEJOS)


class Mixta(Vida):
    """La Visa en dólares, que se puede pagar desde la cuenta en dólares o desde la cuenta en pesos."""

    def __init__(self, db, e):  # noqa: F811
        super().__init__(db, e, usd=True)
        self.pesos = e["billetera"]
        self.pesos_inicial = D(self.pesos.saldo_actual)

    def con_pesos(self, resumen, pesos=None, dolares=None, antes=0, **extra):
        venc = self.vencs[resumen]
        return pago_resumen_service.pagar_resumen_tarjeta(
            self.db, self.uid, self.tarjeta.id, fecha_pago=venc - timedelta(days=antes), fecha_resumen=venc,
            billetera_id=self.pesos.id, moneda=USD, monto=None if dolares is None else D(dolares), pesificar=True,
            total_pesos=None if pesos is None else D(pesos), **extra)

    def dolar(self, dia, venta):
        self.db.add(CotizacionDolar(fecha=dia, tipo="oficial", compra=D(venta), venta=D(venta), promedio=D(venta)))
        self.db.commit()

    def salieron_pesos(self):
        self.db.expire_all()
        return self.pesos_inicial - D(self.pesos.saldo_actual)

    def gastos(self, desde=ANIO[0], hasta=ANIO[1]):
        """(pesos, dólares) gastados, en SQL y en memoria."""
        return tuple(total(self.db, self.e, desde, hasta, LEJOS, moneda=m) for m in ("ARS", "USD"))

    def hijas(self, compra):
        self.db.expire_all()
        return self.db.scalars(select(Transaccion).join(Cuota, Cuota.transaccion_id == Transaccion.id).where(
            Transaccion.grupo_cuotas_id == compra.grupo_cuotas_id).order_by(Cuota.numero_cuota)).all()

    def cuentan(self, compra):
        """Por cuánto y en qué moneda cuenta cada cuota de la compra."""
        return [(D(h.monto), h.moneda) for h in self.hijas(compra)]

    def todo(self):
        return (self.deuda(), self.salio(), self.salieron_pesos(), self.gastos(), sorted(
            (str(c.id), c.pagada, D(monto_efectivo_cuota(c)), D(c.transaccion.monto), c.transaccion.moneda,
             c.transaccion.monto_original, c.transaccion.moneda_original, c.transaccion.cotizacion_aplicada,
             c.transaccion.tipo_dolar_usado, c.transaccion.fecha, c.transaccion.categoria_id) for c in self.cuotas()))


@pytest.mark.parametrize("montos, pesos", [
    (["20"], "39000"),
    (["20", "30.55", "49.45"], "130000.01"),
    (["0.99", "15.49", "8.99"], "33333.33"),
    (["33.33", "33.33", "33.34"], "100000"),
    (["200", "0.01"], "260000"),
])
def test_todo_con_pesos_cuenta_justo_lo_que_salio(db, e, montos, pesos):  # noqa: F811
    v = Mixta(db, e)
    compras = [v.comprar(OCTUBRE, m, dias=n) for n, m in enumerate(montos)]
    antes = v.todo()
    pago = v.con_pesos(OCTUBRE, pesos)
    assert (v.deuda(), v.salieron_pesos(), v.salio()) == (0, D(pesos), 0)
    assert v.gastos() == (D(pesos), 0)
    for compra, m in zip(compras, montos):
        (hija,) = v.hijas(compra)
        assert (hija.moneda, D(hija.monto_original), hija.moneda_original) == (ARS, D(m), USD)
        assert (hija.tipo_dolar_usado, hija.categoria_id) == ("informado", e["cat_alim"].id)
    # Un solo movimiento de pago: el impuesto está adentro
    assert db.scalars(select(Transaccion).where(Transaccion.pago_origen_id == pago.id)).all() == []
    v.borrar(pago)
    assert v.todo() == antes


def test_con_dolares_propios_queda_como_siempre(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "20")
    v.pagar(OCTUBRE)
    assert (v.cuentan(compra), v.gastos(), v.salio()) == ([(D(20), USD)], (0, D(20)), D(20))
    assert v.hijas(compra)[0].moneda_original is None


@pytest.mark.parametrize("dias, venta, esperado", [(0, "1000", "26000"), (3, "1200", "31200"), (-6, "1500.55", "39014.30")])
def test_sin_decir_cuanto_queda_estimado_con_el_dolar_del_dia_del_pago(db, e, dias, venta, esperado):  # noqa: F811
    """Cargado días después: vale el dólar del día que pagó, más el 30% de la tarjeta."""
    v = Mixta(db, e)
    compra, venc = v.comprar(OCTUBRE, "20"), v.vencs[OCTUBRE]
    v.dolar(venc - timedelta(days=dias), venta)
    v.dolar(LEJOS, "9999")
    pago = v.con_pesos(OCTUBRE, antes=dias)
    assert (pago.monto, pago.tipo_dolar_usado, v.salieron_pesos()) == (D(esperado), "estimado", D(esperado))
    assert v.cuentan(compra) == [(D(esperado), ARS)]
    assert v.hijas(compra)[0].tipo_dolar_usado == "estimado"


def test_sin_dolar_de_ese_dia_usa_el_mas_cercano_y_sin_ninguno_pregunta(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra, venc = v.comprar(OCTUBRE, "20"), v.vencs[OCTUBRE]
    foto = v.todo()
    with pytest.raises(HTTPException) as error:
        v.con_pesos(OCTUBRE)
    assert (error.value.status_code, error.value.detail) == (400, "Decinos cuánto te salió en pesos.")
    db.rollback()
    assert v.todo() == foto
    v.dolar(venc + timedelta(days=40), "2000")
    pago = v.con_pesos(OCTUBRE)
    assert v.cuentan(compra) == [(D(52000), ARS)]
    v.borrar(pago)
    v.dolar(venc - timedelta(days=30), "1000")
    v.con_pesos(OCTUBRE)
    assert v.cuentan(compra) == [(D(26000), ARS)]


def test_la_web_vieja_sigue_andando(db, e):  # noqa: F811
    """La que manda pesos y percepción por separado: se suman en un solo movimiento."""
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "20")
    v.con_pesos(OCTUBRE, cotizacion_personalizada=D(1000), monto_pesos_personalizado=D(20000),
                monto_percepcion_personalizado=D(6000))
    assert (v.cuentan(compra), v.salieron_pesos()) == ([(D(26000), ARS)], D(26000))


def test_en_parte_no_cambia_nada_hasta_terminar_de_pagarla(db, e):  # noqa: F811
    """40 dólares a 1.000 y 60 a 1.500: costó 130.000."""
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "100")
    uno = v.con_pesos(OCTUBRE, "40000", "40", antes=5)
    assert (v.cuentan(compra), v.deuda(), v.gastos()) == ([(D(100), USD)], D(60), (0, D(100)))
    dos = v.con_pesos(OCTUBRE, "90000", "60", antes=2)
    assert (v.cuentan(compra), v.deuda(), v.gastos()) == ([(D(130000), ARS)], 0, (D(130000), 0))
    v.borrar(uno)
    assert (v.cuentan(compra), v.deuda()) == ([(D(100), USD)], D(40))
    v.borrar(dos)
    assert (v.cuentan(compra), v.deuda(), v.salieron_pesos()) == ([(D(100), USD)], D(100), 0)


@pytest.mark.parametrize("en_pesos, pesos, cuenta", [
    ("60", "78000", (D(130000), ARS)),   # la mayor parte en pesos: todo a ese cambio
    ("50", "65000", (D(130000), ARS)),   # mitad y mitad: pesos
    ("40", "52000", (D(100), USD)),      # la mayor parte en dólares
])
@pytest.mark.parametrize("pesos_primero", [True, False])
def test_parte_con_pesos_y_parte_con_dolares(db, e, en_pesos, pesos, cuenta, pesos_primero):  # noqa: F811
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "100")
    resto = str(100 - int(en_pesos))
    if pesos_primero:
        v.con_pesos(OCTUBRE, pesos, en_pesos, antes=3)
        v.pagar(OCTUBRE, resto, antes=1)
    else:
        v.pagar(OCTUBRE, resto, antes=3)
        v.con_pesos(OCTUBRE, pesos, en_pesos, antes=1)
    assert (v.cuentan(compra), v.deuda()) == ([cuenta], 0)


def test_dos_compras_y_dos_pagos_la_mas_vieja_primero(db, e):  # noqa: F811
    """La vieja se cubre con el primer pago (a 1.000) y la nueva con dólares."""
    v = Mixta(db, e)
    nueva = v.comprar(OCTUBRE, "30")
    vieja = v.comprar(OCTUBRE, "70", dias=6)
    v.con_pesos(OCTUBRE, "70000", "70", antes=4)
    v.pagar(OCTUBRE, "30", antes=1)
    assert (v.cuentan(vieja), v.cuentan(nueva), v.deuda()) == ([(D(70000), ARS)], [(D(30), USD)], 0)
    assert v.gastos() == (D(70000), D(30))


def test_corregir_los_pesos_corrige_el_gasto(db, e):  # noqa: F811
    v = Mixta(db, e)
    v.dolar(v.vencs[OCTUBRE], "1000")
    compras = [v.comprar(OCTUBRE, m, dias=n) for n, m in enumerate(("20", "80"))]
    pago = v.con_pesos(OCTUBRE)
    assert v.gastos() == (D(130000), 0)
    v.editar(pago, monto_original=D(100), moneda=ARS, **{"monto": D("145000.50")})
    assert (v.gastos(), v.salieron_pesos(), v.deuda()) == ((D("145000.50"), 0), D("145000.50"), 0)
    assert {v.hijas(c)[0].tipo_dolar_usado for c in compras} == {"informado"}


def test_bajar_los_dolares_del_pago_la_devuelve_a_dolares(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "100")
    pago = v.con_pesos(OCTUBRE, "130000")
    v.editar(pago, monto=D(78000), moneda=ARS, monto_original=D(60))
    assert (v.cuentan(compra), v.deuda()) == ([(D(100), USD)], D(40))
    v.editar(pago, monto=D(130000), moneda=ARS, monto_original=D(100))
    assert (v.cuentan(compra), v.deuda()) == ([(D(130000), ARS)], 0)


def test_cambiar_el_pago_a_la_cuenta_en_dolares(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "100")
    pago = v.con_pesos(OCTUBRE, "130000")
    v.editar(pago, monto=D(100), moneda=USD, billetera_id=e["usd"].id)
    assert (v.cuentan(compra), v.deuda(), v.gastos()) == ([(D(100), USD)], 0, (0, D(100)))
    assert (v.salieron_pesos(), v.salio()) == (0, D(100))


def test_cambiar_solo_el_dia_del_pago(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra, venc = v.comprar(OCTUBRE, "100"), v.vencs[OCTUBRE]
    pago = v.con_pesos(OCTUBRE, "130000", antes=6)
    assert v.cuenta_el(compra) == venc - timedelta(days=6)
    v.editar(pago, fecha=venc - timedelta(days=2), monto_original=D(100))
    assert (v.cuenta_el(compra), v.cuentan(compra)) == (venc - timedelta(days=2), [(D(130000), ARS)])


def test_cuotas_cada_una_por_lo_que_salio_ese_mes(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "60", cuotas=3)
    v.con_pesos(OCTUBRE, "20000")
    v.pagar(NOVIEMBRE)
    v.con_pesos(DICIEMBRE, "31000")
    assert v.cuentan(compra) == [(D(20000), ARS), (D(20), USD), (D(31000), ARS)]
    assert (v.gastos(), v.deuda()) == ((D(51000), D(20)), 0)


def test_adelantar_no_pierde_plata_de_dos_resumenes(db, e):  # noqa: F811
    """Paga noviembre sin haber pagado octubre: el pago cubre los dos."""
    v = Mixta(db, e)
    a, b = v.comprar(OCTUBRE, "40"), v.comprar(NOVIEMBRE, "60")
    v.con_pesos(NOVIEMBRE, "150000")
    assert (v.cuentan(a), v.cuentan(b), v.deuda()) == ([(D(60000), ARS)], [(D(90000), ARS)], 0)


def test_con_devolucion_en_el_mismo_resumen(db, e):  # noqa: F811
    """Compró por 100 y le devolvieron 20: pagó 80 dólares con 104.000 pesos."""
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "100")
    v.reintegro(compra, "20")
    v.con_pesos(OCTUBRE, "104000")
    assert (v.cuentan(compra), v.deuda()) == ([(D(130000), ARS)], 0)
    assert v.gastos() == (D(104000), 0)


def test_cancelar_las_cuotas_que_faltan_no_toca_las_pagadas(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "60", cuotas=3)
    v.con_pesos(OCTUBRE, "26000")
    cuotas_service.cancelar_grupo(db, compra.grupo_cuotas_id, v.uid)
    assert v.cuentan(compra)[0] == (D(26000), ARS)
    assert (v.gastos(), v.deuda()) == ((D(26000), 0), 0)


def test_se_ve_en_los_movimientos_con_sus_dolares(db, e):  # noqa: F811
    v = Mixta(db, e)
    v.dolar(v.vencs[OCTUBRE], "1000")
    v.comprar(OCTUBRE, "20", desc="Steam")
    v.comprar(NOVIEMBRE, "30", desc="Spotify")
    v.con_pesos(OCTUBRE)
    v.con_pesos(NOVIEMBRE, "45000")
    movs = historial_service.listar_movimientos(db, v.uid, fecha_hasta=LEJOS, hoy=LEJOS).items
    vistos = {(m.titulo, D(m.monto), m.moneda, m.aclaracion) for m in movs if m.etiqueta == "Gasto"}
    assert vistos == {("Steam", D(26000), "ARS", "US$20 pagados con pesos (estimado)"),
                      ("Spotify", D(45000), "ARS", "US$30 pagados con pesos")}
    assert {(m.titulo, m.monto_dolares) for m in movs if m.etiqueta == "Gasto"} == {("Steam", D(20)), ("Spotify", D(30))}
    assert all(m.monto_dolares is None for m in movs if m.etiqueta != "Gasto")


@pytest.mark.parametrize("pagos, esperado", [
    ([], (None, False)),
    ([None], (None, False)),                     # con dólares propios
    (["26000"], (D(26000), False)),
    (["26000", None], (D(26000), False)),        # una con pesos y otra con dólares
    (["26000", "27000", "28000"], (D(81000), False)),
    (["26000", ""], (D(52000), True)),           # la segunda no dijo cuánto: queda estimada
])
def test_el_detalle_dice_cuantos_pesos_salio(db, e, pagos, esperado):  # noqa: F811
    v = Mixta(db, e)
    v.dolar(v.vencs[NOVIEMBRE], "1000")
    compra = v.comprar(OCTUBRE, "60", cuotas=3)
    for resumen, pesos in zip((OCTUBRE, NOVIEMBRE, DICIEMBRE), pagos):
        if pesos is None:
            v.pagar(resumen)
        else:
            v.con_pesos(resumen, pesos or None)
    r = mapear_grupo_resumen(db, db.get(GrupoCuotas, compra.grupo_cuotas_id))
    assert (r["pagado_en_pesos"], r["pesos_estimados"]) == esperado
    assert (r["moneda"], r["total_pagado"]) == ("USD", 20 * len(pagos))


@pytest.mark.parametrize("semilla", range(25))
def test_vidas_al_azar(db, e, semilla):  # noqa: F811
    """Compras, pagos en parte, correcciones y borrados mezclados: nunca se pierde ni se inventa un centavo."""
    azar = random.Random(semilla)
    v = Mixta(db, e)
    for resumen in (OCTUBRE, NOVIEMBRE, DICIEMBRE):
        for n in range(azar.randint(1, 3)):
            v.comprar(resumen, D(azar.randint(100, 20000)) / 100, dias=n, cuotas=azar.choice([1, 1, 3]))
    inicio = v.todo()
    pagos, solo_pesos = [], semilla % 2 == 0
    for resumen in range(len(v.vencs)):
        for _ in range(azar.randint(1, 3)):
            venc = v.vencs[resumen]
            debe = pago_resumen_service._pendiente_hasta(db, v.tarjeta, USD, venc).total
            if debe <= 0:
                break
            parte = debe if azar.random() < 0.5 else max(D("0.01"), (debe * azar.randint(10, 90) / 100).quantize(D("0.01")))
            if solo_pesos or azar.random() < 0.5:
                pagos.append(v.con_pesos(resumen, D(azar.randint(1000, 90000000)) / 100, parte, antes=azar.randint(0, 6)))
            else:
                pagos.append(v.pagar(resumen, parte, antes=azar.randint(0, 6)))
    comprado = sum(D(monto_efectivo_cuota(c)) for c in v.cuotas())
    en_dolares = sum(D(h.monto_original or h.monto) for h in db.scalars(
        select(Transaccion).join(Cuota, Cuota.transaccion_id == Transaccion.id)))
    assert en_dolares == comprado  # los dólares de cada compra nunca se pierden
    if solo_pesos and v.deuda() == 0:
        assert v.gastos() == (v.salieron_pesos(), 0)  # lo gastado es exactamente lo que salió
    azar.shuffle(pagos)
    for pago in pagos:
        v.borrar(pago)
    assert v.todo() == inicio


# ---------------------------------------------------------------- Pagos viejos y rutas

def pago_viejo(v, resumen, pesos, impuesto):
    """Como se anotaba antes: la percepción en su propio movimiento y la compra contando en dólares."""
    pago = v.con_pesos(resumen, pesos)
    impuestos = pago_resumen_service._subcategoria_impuestos_banco(v.db, v.db.get(Categoria, pago.categoria_id))
    transaccion_service.crear_transaccion(v.db, v.uid, TransaccionCreate(
        tipo=pago.tipo, monto=D(impuesto), moneda=ARS, fecha=pago.fecha, descripcion="Percepción compras exterior",
        categoria_id=pago.categoria_id, subcategoria_id=impuestos.id, metodo_pago=pago.metodo_pago,
        billetera_id=pago.billetera_id, tarjeta_id=pago.tarjeta_id, pago_origen_id=pago.id))
    pago.tipo_dolar_usado = "oficial"
    for cuota in v.cuotas():
        if cuota.transaccion_pago_id == pago.id:
            gasto_en_pesos_service.volver_a_la_deuda(cuota)
    v.db.commit()
    return pago


def test_un_pago_viejo_no_cambia_solo_y_al_corregirlo_suma_justo(db, e):  # noqa: F811
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "20")
    pago = pago_viejo(v, OCTUBRE, "20000", "6000")
    foto = v.todo()
    assert (v.cuentan(compra), v.salieron_pesos()) == ([(D(20), USD)], D(26000))
    # Lo que pasa en otro resumen no lo toca
    otra = v.comprar(NOVIEMBRE, "10")
    v.borrar(v.con_pesos(NOVIEMBRE, "15000"))
    v.borrar(otra)
    assert v.todo() == foto
    # Si corrige los pesos, la compra pasa a pesos y el impuesto sigue en su movimiento: nada se suma dos veces
    v.editar(pago, monto_original=D(20), moneda=ARS, monto=D(22000))
    assert (v.cuentan(compra), v.salieron_pesos(), v.gastos()) == ([(D(22000), ARS)], D(28000), (D(28000), 0))
    v.borrar(pago)
    assert (v.cuentan(compra), v.salieron_pesos(), v.deuda()) == ([(D(20), USD)], 0, D(20))


@pytest.fixture
def web(db, e):  # noqa: F811
    usuario = e["usuario"]
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: usuario
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def test_rutas(db, e, web, monkeypatch):  # noqa: F811
    v = Mixta(db, e)
    v.comprar(OCTUBRE, "20")
    v.comprar(NOVIEMBRE, "10")
    ruta, venc = f"/tarjetas/{v.tarjeta.id}", v.vencs[OCTUBRE]

    def pagar(dia, resumen=venc, cuenta=v.pesos, pesificar=True, **datos):
        return web.post(f"{ruta}/pagar", headers={"Idempotency-Key": str(uuid4())}, json={
            "moneda": "USD", "pesificar": pesificar, "billetera_id": str(cuenta.id), "fecha_resumen": resumen.isoformat(),
            "fecha_pago": dia.isoformat(), **datos})

    def con_que():
        listas = [web.get(r).json() for r in ("/tarjetas", f"/tarjetas/billetera/{v.tarjeta.billetera_id}")]
        return tuple(t["paga_dolares_con"] for lista in listas for t in lista if t["id"] == str(v.tarjeta.id))

    assert con_que() == (None, None)
    futura = pagar(LEJOS + timedelta(days=1), total_pesos=26000)
    assert (futura.status_code, futura.json()["error"]["message"]) == (400, "La fecha del pago no puede ser futura.")
    for malo in (0, -5):
        assert pagar(venc, total_pesos=malo).status_code == 422
    assert v.deuda() == 30
    hecho = pagar(venc, total_pesos=27000.5)
    assert hecho.status_code in (200, 201), hecho.text
    assert (v.salieron_pesos(), v.deuda(), con_que()) == (D("27000.50"), 10, ("pesos", "pesos"))
    assert pagar(v.vencs[NOVIEMBRE], v.vencs[NOVIEMBRE], v.cuenta, False).status_code in (200, 201)
    assert (v.deuda(), con_que()) == (0, ("dolares", "dolares"))
    assert web.get(f"{ruta}/ultimo-reintegro").json() == {"destino": "resumen", "billetera_id": None}
    assert web.get(f"/tarjetas/{uuid4()}/ultimo-reintegro").status_code == 404


def test_importar_el_resumen_de_una_cuota_ya_pagada_con_pesos(db, e):  # noqa: F811
    """Sigue contando por lo que salió: los 20 del resumen son dólares, no $20."""
    v = Mixta(db, e)
    compra = v.comprar(OCTUBRE, "60", cuotas=3)
    v.con_pesos(OCTUBRE, "25000")
    v.con_pesos(NOVIEMBRE, "26000")
    antes = (v.cuentan(compra), v.gastos(), v.salieron_pesos(), v.deuda())
    cruda = TransaccionCruda(fecha=v.vencs[NOVIEMBRE] - timedelta(days=15), descripcion=compra.descripcion, monto=D(20),
                             moneda="USD", categoria_id=e["cat_alim"].id, cuota_actual=2, cuota_total=3)
    imp = ImportacionResumen(
        id=uuid4(), usuario_id=v.uid, admin_id=v.uid, tarjeta_id=v.tarjeta.id, banco_detectado="galicia", nombre_archivo="r.pdf",
        estado=list(EstadoImportacion)[0], total_detectadas=0, total_importadas=0, total_duplicadas=0,
        transacciones_parseadas=[cruda.model_dump(mode="json")])
    db.add(imp)
    db.commit()
    r = persistencia_service.importar_transacciones_resumen(
        db, v.uid, v.tarjeta.id, imp.id, v.pesos.id, v.cuenta.id, [cruda])
    assert r["importadas"] == 1
    assert (v.cuentan(compra), v.gastos(), v.salieron_pesos(), v.deuda()) == antes
    assert v.hijas(compra)[1].import_hash


@pytest.mark.parametrize("con_pesos, egresos", [(True, {"ars": 111000.0, "usd": -10.0}), (False, {"ars": 0.0, "usd": 50.0})])
def test_inicio_carga_aunque_te_devuelvan_mas_de_lo_que_gastaste(db, e, web, monkeypatch, con_pesos, egresos):  # noqa: F811
    """Compró por US$60, lo pagó con pesos y la promo le devolvió US$10 a su cuenta en dólares."""
    v = Mixta(db, e)
    venc = v.vencs[OCTUBRE]
    fijar_hoy(monkeypatch, venc)
    compra = v.comprar(OCTUBRE, "60", desc="Steam")
    v.con_pesos(OCTUBRE, "111000") if con_pesos else v.pagar(OCTUBRE)
    reintegro_service.registrar_o_actualizar_reintegro(
        db, v.uid, compra.id, D(10), True, venc, destino="cuenta", billetera_id=v.cuenta.id)
    r = web.get("/dashboard/resumen-completo", params={"desde": venc.replace(day=1).isoformat(), "hasta": venc.isoformat()})
    assert r.status_code == 200, r.text
    resumen = r.json()["resumen"]
    assert {m: resumen["balance"][m]["egresos"] for m in ("ars", "usd")} == egresos
    steam = [m for m in resumen["ultimos_movimientos"] if m["descripcion"] == "Steam" and not m["reintegro_de_id"]]
    assert [m["monto_dolares"] for m in steam] == [60.0 if con_pesos else None]
