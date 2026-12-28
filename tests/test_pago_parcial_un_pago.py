# -*- coding: utf-8 -*-
"""
Pagos del resumen (en parte, editados y borrados) con compras con tarjeta en un pago.

Reglas que se cruzan acá:
- La compra en un pago cuenta al vencer el resumen, o el día que el resumen termina de pagarse entero si es antes
  (un pago en parte no adelanta nada). Siempre una sola vez y entera.
- La deuda es lo comprado menos lo pagado: editar o borrar un pago la mueve lo mismo que la cuenta.
- El aviso de presupuesto sale una sola vez, con el pago ya guardado; mirar cómo quedaría no avisa.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
import gc
import random

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.notificacion import Notificacion
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import TransaccionUpdate
from app.services import (
    calendario_tarjeta_service,
    pago_resumen_editar_service,
    pago_resumen_service,
    presupuesto_service,
    reintegro_service,
    transaccion_service,
)
from app.services.notificacion_service import obtener_configuracion
from app.utils.cuotas import monto_efectivo_cuota
from tests.reloj import fijar_hoy
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    ANIO,
    _sqlite_compat,
    comprar,
    db,
    e,
    entorno,
    total,
)
from tests.test_tarjeta_un_pago_presupuestos import crear, usado

LEJOS = date(2027, 12, 31)
MONEDAS = pytest.mark.parametrize("usd", [False, True], ids=["pesos", "dolares"])
OCTUBRE, NOVIEMBRE, DICIEMBRE = 0, 1, 2


class Vida:
    """La Visa del entorno (cierra el 28, vence el 10) manejada como lo hace la persona, con los servicios reales."""

    def __init__(self, db: Session, e, usd=False):
        self.db, self.e, self.usd = db, e, usd
        self.moneda = Moneda.USD if usd else Moneda.ARS
        self.tarjeta = e["visa_usd"] if usd else e["tarjeta"]
        self.cuenta = e["usd"] if usd else e["billetera"]
        self.uid = e["usuario"].id
        self.inicial = D(self.cuenta.saldo_actual)
        self.vencs = [v for _c, v in calendario_tarjeta_service.resumenes(
            self.tarjeta, date(2026, 10, 1), date(2027, 6, 30))]

    def comprar(self, resumen: int, monto, dias=0, **extra):
        """Compra que entra en ese resumen: unos 25 días antes de vencer, siempre antes del cierre."""
        dia = calendario_tarjeta_service.cierre_de_vencimiento(self.tarjeta, self.vencs[resumen]) - timedelta(days=5 + dias)
        compra = comprar(self.db, self.e, dia, str(monto), usd=self.usd, **extra)
        self.db.commit()
        return compra

    def reintegro(self, compra, monto, dia=None, resumen=None):
        reintegro_service.registrar_o_actualizar_reintegro(
            self.db, self.uid, compra.id, D(monto), True, dia or compra.fecha, resumen=resumen)

    def pagar(self, resumen: int, monto=None, antes=0):
        venc = self.vencs[resumen]
        return pago_resumen_service.pagar_resumen_tarjeta(
            self.db, self.uid, self.tarjeta.id, fecha_pago=venc - timedelta(days=antes), fecha_resumen=venc,
            billetera_id=self.cuenta.id, moneda=self.moneda, monto=None if monto is None else D(monto))

    def editar(self, pago, monto=None, **cambios):
        if monto is not None:
            cambios["monto_total_pago"] = D(monto)
        return transaccion_service.actualizar_transaccion(self.db, self.uid, pago.id, TransaccionUpdate(**cambios))

    def borrar(self, tx):
        transaccion_service.eliminar_transaccion(self.db, self.uid, tx.id)

    def cuotas(self):
        self.db.expire_all()
        return self.db.scalars(
            select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .where(GrupoCuotas.tarjeta_id == self.tarjeta.id)).all()

    def deuda(self):
        sin_pagar = sum((D(monto_efectivo_cuota(c)) for c in self.cuotas() if not c.pagada), D(0))
        saldos = self.db.scalars(select(SaldoArrastradoTarjeta).where(
            SaldoArrastradoTarjeta.tarjeta_id == self.tarjeta.id,
            SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO)).all()
        return sin_pagar + sum((D(s.monto_restante) for s in saldos), D(0))

    def salio(self):
        self.db.expire_all()
        return self.inicial - D(self.cuenta.saldo_actual)

    def diferencia(self, pago):
        return sum((D(t.monto) for t in self.db.scalars(
            select(Transaccion).where(Transaccion.pago_origen_id == pago.id))), D(0))

    def gasto(self, desde, hasta, hoy=LEJOS):
        """Lo gastado, en SQL y en memoria. Incluye las diferencias de los pagos."""
        return total(self.db, self.e, desde, hasta, hoy, moneda=self.moneda.value)

    def cuenta_el(self, compra):
        """El único día en que cuenta la compra."""
        self.db.expire_all()
        dias = self.db.scalars(
            select(Transaccion.fecha).join(Cuota, Cuota.transaccion_id == Transaccion.id)
            .where(Transaccion.grupo_cuotas_id == compra.grupo_cuotas_id)).all()
        assert len(dias) == 1
        return dias[0]

    def foto(self):
        return (self.deuda(), self.salio(), self.gasto(*ANIO),
                sorted((str(c.id), c.pagada, c.transaccion.fecha) for c in self.cuotas()))


# ---------------------------------------------------------------- 1. Los tres momentos

MOMENTOS = pytest.mark.parametrize("antes", [7, 0], ids=["pago_antes_de_vencer", "pago_al_vencer"])


@MONEDAS
@MOMENTOS
@pytest.mark.parametrize("parte, nuevo", [
    ("40000", "60000"), ("40000", "10000"), ("40000", "100000"), ("100000", "40000"), ("0.01", "99999.99"),
    ("33333.33", "66666.67"),
])
def test_pago_en_parte_editado_y_borrado(db, e, monkeypatch, usd, antes, parte, nuevo):  # noqa: F811
    """La compra cuenta una sola vez, entera: el día del pago solo si la cubre toda; si no, cuando vence."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra = v.comprar(OCTUBRE, "100000")
    venc = v.vencs[OCTUBRE]
    dia_pago = venc - timedelta(days=antes)

    def cuenta(monto):
        return dia_pago if D(monto) == 100000 else venc

    inicio = v.foto()
    assert v.cuenta_el(compra) == venc
    assert v.gasto(*ANIO, hoy=venc - timedelta(days=1)) == 0

    pago = v.pagar(OCTUBRE, parte, antes=antes)
    assert (v.deuda(), v.salio(), v.cuenta_el(compra)) == (D(100000) - D(parte), D(parte), cuenta(parte))
    con_pago = v.foto()

    v.editar(pago, nuevo)
    assert (v.deuda(), v.salio(), v.cuenta_el(compra)) == (D(100000) - D(nuevo), D(nuevo), cuenta(nuevo))
    assert v.gasto(cuenta(nuevo), cuenta(nuevo)) == v.gasto(*ANIO) == 100000

    v.editar(pago, parte)
    assert v.foto() == con_pago
    v.borrar(pago)
    assert v.foto() == inicio


@MONEDAS
def test_cambiar_la_fecha_del_pago_lleva_la_compra(db, e, monkeypatch, usd):  # noqa: F811
    """Antes de vencer cuenta el día del pago; después de vencer, el día que vence."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra, venc = v.comprar(OCTUBRE, "100000"), v.vencs[OCTUBRE]
    pago = v.pagar(OCTUBRE, "100000")
    for dias, cuenta in ((-9, -9), (-2, -2), (0, 0), (15, 0), (-1, -1)):
        v.editar(pago, fecha=venc + timedelta(days=dias))
        assert v.cuenta_el(compra) == venc + timedelta(days=cuenta)
        assert (v.deuda(), v.gasto(*ANIO)) == (0, D(100000))
    v.editar(pago, "50000", fecha=venc - timedelta(days=4))  # las dos cosas juntas: ya no la cubre
    assert (v.cuenta_el(compra), v.deuda()) == (venc, D(50000))
    v.editar(pago, fecha=venc - timedelta(days=8))  # un pago en parte se mueve y la compra no
    assert (v.cuenta_el(compra), v.gasto(*ANIO)) == (venc, D(100000))
    resto = v.pagar(OCTUBRE, "50000", antes=3)
    assert v.cuenta_el(compra) == venc - timedelta(days=3)
    v.editar(resto, fecha=venc - timedelta(days=1))  # manda el que la terminó de pagar
    assert v.cuenta_el(compra) == venc - timedelta(days=1)
    v.editar(resto, fecha=venc - timedelta(days=9))  # quedó antes que el primero: cuenta el último de los dos
    assert v.cuenta_el(compra) == venc - timedelta(days=8)
    v.editar(resto, fecha=venc + timedelta(days=5))
    assert v.cuenta_el(compra) == venc


@MONEDAS
def test_varios_pagos_del_mismo_resumen_antes_de_vencer(db, e, monkeypatch, usd):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compras = [v.comprar(OCTUBRE, m, dias=n) for n, m in enumerate(("60000", "40000"))]
    pagos = [v.pagar(OCTUBRE, m, antes=a) for m, a in (("10000", 9), ("20000", 5), ("70000", 1))]
    venc = v.vencs[OCTUBRE]
    assert (v.deuda(), v.salio()) == (0, D(100000))
    assert [v.cuenta_el(c) for c in compras] == [venc - timedelta(days=1)] * 2  # el día que se terminó de pagar
    v.editar(pagos[1], "5000")
    assert [v.cuenta_el(c) for c in compras] == [venc] * 2
    assert (v.deuda(), v.salio(), v.gasto(*ANIO)) == (D(15000), D(85000), D(100000))
    v.borrar(pagos[0])
    assert (v.deuda(), v.salio(), v.gasto(*ANIO)) == (D(25000), D(75000), D(100000))
    v.borrar(pagos[2])
    v.borrar(pagos[1])
    assert (v.deuda(), v.salio()) == (D(100000), 0)
    assert [v.cuenta_el(c) for c in compras] == [v.vencs[OCTUBRE]] * 2


@MONEDAS
def test_pago_de_mas_la_diferencia_es_otro_gasto(db, e, monkeypatch, usd):  # noqa: F811
    """Compra de 100.000 y pagó 130.000: 100.000 de la compra y 30.000 de cargos, sin repetir nada."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra = v.comprar(OCTUBRE, "100000")
    pago = v.pagar(OCTUBRE, "40000", antes=3)
    v.editar(pago, "130000")
    assert (v.deuda(), v.salio(), v.diferencia(pago), v.gasto(*ANIO)) == (0, D(130000), D(30000), D(130000))
    v.editar(pago, "90000")
    assert (v.deuda(), v.salio(), v.diferencia(pago), v.gasto(*ANIO)) == (D(10000), D(90000), 0, D(100000))
    v.borrar(pago)
    assert (v.deuda(), v.salio(), v.gasto(*ANIO), v.cuenta_el(compra)) == (
        D(100000), 0, D(100000), v.vencs[OCTUBRE])


@MONEDAS
def test_borrar_la_compra_de_un_resumen_pagado_en_parte(db, e, monkeypatch, usd):  # noqa: F811
    """Dos compras y un pago en parte antes de vencer: al borrar una, la otra sigue contando al vencer."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    una, otra = v.comprar(OCTUBRE, "60000"), v.comprar(OCTUBRE, "40000", dias=1)
    v.pagar(OCTUBRE, "30000", antes=5)
    venc = v.vencs[OCTUBRE]
    assert v.cuenta_el(una) == venc
    v.borrar(otra)
    assert (v.cuenta_el(una), v.gasto(*ANIO), v.salio()) == (venc, D(60000), D(30000))
    v.pagar(OCTUBRE, "30000", antes=2)
    assert (v.cuenta_el(una), v.deuda()) == (venc - timedelta(days=2), 0)


@MONEDAS
def test_borrar_una_compra_deja_el_resumen_pagado_entero(db, e, monkeypatch, usd):  # noqa: F811
    """Pagó 60.000 de 100.000 y borra la de 40.000: lo que queda estaba pagado entero desde ese día."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    una, otra = v.comprar(OCTUBRE, "60000"), v.comprar(OCTUBRE, "40000", dias=1)
    v.pagar(OCTUBRE, "60000", antes=5)
    assert v.cuenta_el(una) == v.vencs[OCTUBRE]
    v.borrar(otra)
    assert (v.cuenta_el(una), v.deuda()) == (v.vencs[OCTUBRE] - timedelta(days=5), 0)


@MONEDAS
def test_compra_cargada_tarde_en_un_resumen_pagado_en_parte(db, e, monkeypatch, usd):  # noqa: F811
    """Pagó 50.000 de 100.000 y después aparece otra de 30.000: cuentan todas el día que no se debe nada."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    venc = v.vencs[OCTUBRE]
    una = v.comprar(OCTUBRE, "100000")
    v.pagar(OCTUBRE, "50000", antes=9)
    tarde = v.comprar(OCTUBRE, "30000", dias=1)
    v.pagar(OCTUBRE, "50000", antes=6)  # cubre lo que faltaba de la primera, no la nueva
    assert (v.cuenta_el(una), v.cuenta_el(tarde), v.deuda()) == (venc, venc, D(30000))
    ultimo = v.pagar(OCTUBRE, "30000", antes=2)
    dia = venc - timedelta(days=2)
    assert (v.cuenta_el(una), v.cuenta_el(tarde), v.deuda()) == (dia, dia, 0)
    v.borrar(ultimo)
    assert (v.cuenta_el(una), v.cuenta_el(tarde), v.deuda()) == (venc, venc, D(30000))


@MONEDAS
def test_un_resumen_viejo_pagado_en_parte_no_cambia_de_mes(db, e, monkeypatch, usd):  # noqa: F811
    """8.22 c: editar, mover o borrar un pago en parte de un resumen viejo no cambia el mes en que cuenta."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra, venc = v.comprar(OCTUBRE, "100000"), v.vencs[OCTUBRE]
    pago = v.pagar(OCTUBRE, "40000", antes=12)
    for cambio in ({"monto": "60000"}, {"fecha": venc - timedelta(days=15)}, {"monto": "20000"},
                   {"fecha": venc + timedelta(days=40)}, {"monto": "99999.99"}):
        v.editar(pago, **cambio)
        assert (v.cuenta_el(compra), v.gasto(*ANIO)) == (venc, D(100000))
    # Lo que falta se paga con el resumen que sigue, después de vencer
    v.comprar(NOVIEMBRE, "10000")
    v.pagar(NOVIEMBRE, antes=5)
    assert (v.cuenta_el(compra), v.deuda()) == (venc, 0)


# ---------------------------------------------------------------- 2. Devolución y el mes siguiente pagado en parte

@MONEDAS
@pytest.mark.parametrize("antes", [0, 6])
@pytest.mark.parametrize("como", ["reintegro", "devolucion"])
@pytest.mark.parametrize("nov, sube, baja_nov, sobra", [
    ("40000", "80000", 5000, 0),        # el caso pedido: los 5.000 bajan noviembre
    (None, "80000", 0, 5000),           # sin pagos en noviembre quedan como diferencia
    ("40000", "75000.01", D("0.01"), 0),
    (None, "75000.01", 0, D("0.01")),
    ("40000", "100000", 25000, 0),      # octubre paga entera su compra: la devolución pasa a noviembre
    ("40000", "135000", 25000, 35000),  # un pago de octubre no paga compras de noviembre: lo demás es diferencia
    ("90000", "100000", 10000, 15000),  # noviembre debía menos que la devolución
    ("100000", "80000", 0, 5000),       # noviembre ya estaba pagado entero
    ("99999.99", "80000", D("0.01"), D("4999.99")),
])
def test_octubre_con_devolucion_y_noviembre(db, e, monkeypatch, usd, antes, como, nov, sube, baja_nov, sobra):  # noqa: F811
    """Octubre: 100.000 con devolución de 25.000 y pagado 75.000. Noviembre: 100.000."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra = v.comprar(OCTUBRE, "100000")
    v.comprar(NOVIEMBRE, "100000")
    if como == "reintegro":
        v.reintegro(compra, "25000")
    else:
        otra = v.comprar(OCTUBRE, "25000", dias=2)
        v.reintegro(otra, "25000")
        v.reintegro(compra, "25000")
        v.borrar(otra)
    octubre = v.pagar(OCTUBRE, "75000", antes=antes)
    noviembre = v.pagar(NOVIEMBRE, nov, antes=antes) if nov else None
    debia = v.deuda()
    assert debia == 100000 - D(nov or 0)
    antes_de_tocar = v.foto()

    visto = pago_resumen_editar_service.ver_pago(db, v.uid, octubre.id, monto_total=D(sube))
    assert visto.diferencia_monto == sobra
    assert v.foto() == antes_de_tocar  # mirar no cambia nada
    v.editar(octubre, sube)
    assert (v.deuda(), v.diferencia(octubre)) == (debia - baja_nov, D(sobra))
    assert v.salio() == D(sube) + D(nov or 0)
    assert v.gasto(*ANIO) == D(175000) + sobra  # las compras, la devolución y lo que quedó de más

    v.editar(octubre, "75000")
    assert v.foto()[:3] == antes_de_tocar[:3]
    v.borrar(octubre)
    assert (v.deuda(), v.salio(), v.gasto(*ANIO)) == (D(175000) - D(nov or 0), D(nov or 0), D(175000))
    if noviembre is not None:
        v.borrar(noviembre)
    assert (v.deuda(), v.salio()) == (D(175000), 0)
    assert all(not c.pagada and c.transaccion.fecha == c.fecha_vencimiento for c in v.cuotas())


def test_reintegro_en_resumen_pagado_en_parte_se_puede_pasar(db, e, monkeypatch):  # noqa: F811
    """Queda en el resumen pagado en parte, se pasa al siguiente y vuelve; cuentan los dos cuando vence."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e)
    compra = v.comprar(OCTUBRE, "100000")
    v.reintegro(compra, "25000")
    v.pagar(OCTUBRE, "50000", antes=4)
    dia = v.vencs[OCTUBRE]
    foto = v.foto()[:3]
    assert v.gasto(dia, dia) == 75000
    v.reintegro(compra, "25000", resumen="siguiente")
    assert (v.gasto(dia, dia), v.gasto(*ANIO), v.salio(), v.cuenta_el(compra)) == (
        D(100000), D(75000), D(50000), dia)
    v.reintegro(compra, "25000", resumen="pagado")
    assert (v.gasto(dia, dia), v.gasto(*ANIO)) == (D(75000), D(75000))
    assert v.foto()[:3] == foto


# ---------------------------------------------------------------- Subir un pago con otro que quedó sobrando

@pytest.fixture
def varios_saldos(db):  # noqa: F811
    """SQLite arma completo un índice que en Postgres solo mira los saldos activos."""
    db.execute(text("DROP INDEX uq_saldos_arrastrados_tarjeta_resumen_moneda_activo"))
    db.commit()


@MONEDAS
@pytest.mark.parametrize("como", ["baja_y_sube", "compra_tarde", "de_una"])
@pytest.mark.parametrize("borra", [False, True], ids=["sin_borrar", "borrada"])
def test_subir_un_pago_con_una_compra_pagada_y_borrada(  # noqa: F811
    db, e, monkeypatch, varios_saldos, usd, como, borra,
):
    """Noviembre tiene una compra pagada y después borrada. Lo que sobra de ese pago no es gasto del de octubre."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    v.comprar(OCTUBRE, "100000")
    octubre = v.pagar(OCTUBRE, "100000")
    mala = v.comprar(NOVIEMBRE, "60000")
    v.pagar(NOVIEMBRE, "60000")
    if borra:
        v.borrar(mala)
    nuevo = "105000"
    if como == "baja_y_sube":
        v.editar(octubre, "90000")
    elif como == "compra_tarde":
        v.comprar(OCTUBRE, "10000", dias=1)
        nuevo = "115000"
    v.editar(octubre, nuevo)
    assert (v.diferencia(octubre), v.deuda()) == (5000, 0)


@pytest.fixture
def relee_al_deshacer(db, monkeypatch):  # noqa: F811
    """Al medir, lo ya guardado se suelta de la memoria y se vuelve a leer, como pasa a veces en el servidor."""
    original = pago_resumen_service.deshacer_pago_resumen

    def deshacer(*args, **kwargs):
        if db.in_nested_transaction():
            gc.collect()
        return original(*args, **kwargs)

    monkeypatch.setattr(pago_resumen_service, "deshacer_pago_resumen", deshacer)


@MONEDAS
@pytest.mark.parametrize("sube", ["5000", "0.01", "90000"])
@pytest.mark.parametrize("corrige", [False, True], ids=["de_una", "noviembre_corregido"])
def test_subir_un_pago_cuya_compra_se_borro(  # noqa: F811
    db, e, monkeypatch, varios_saldos, relee_al_deshacer, usd, sube, corrige,
):
    """
    El pago de 60.000 quedó sin compra y después entró otra de 100.000, con 40.000 pagados en noviembre.
    Al subirlo cubre los 60.000 que faltan: no puede quedar gasto de más y deuda a la vez.
    """
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    mala = v.comprar(OCTUBRE, "60000")
    octubre = v.pagar(OCTUBRE, "60000")
    v.borrar(mala)
    v.comprar(OCTUBRE, "100000", dias=1)
    noviembre = v.pagar(NOVIEMBRE, "30000" if corrige else "40000")
    if corrige:
        v.editar(noviembre, "40000")
    assert v.deuda() == 60000
    v.editar(octubre, D(60000) + D(sube))
    assert (v.diferencia(octubre), v.deuda()) == (D(sube), 0)


@pytest.mark.parametrize("semilla", range(40))
def test_subir_pagos_con_compras_borradas_al_azar(db, e, monkeypatch, varios_saldos, semilla):  # noqa: F811
    subir_pagos_al_azar(db, e, monkeypatch, semilla)


def subir_pagos_al_azar(db, e, monkeypatch, semilla):  # noqa: F811
    """
    Con compras ya pagadas que se borran, al subir un pago: lo que no queda como diferencia baja la deuda,
    y si queda diferencia es porque ya no se debe nada de ese resumen ni de los anteriores.
    """
    fijar_hoy(monkeypatch, LEJOS)
    azar = random.Random(semilla)
    v = Vida(db, e, usd=semilla % 3 == 0)
    compras, pagos = [], []
    for _paso in range(18):
        accion, resumen = azar.choice("CCCCRPPPXXEEEEE"), azar.randrange(4)
        if accion == "C":
            cuotas = azar.choice([1, 1, 3])
            compras.append(v.comprar(resumen, azar.randint(1, 90) * 3000, dias=azar.randrange(12), cuotas=cuotas))
        elif accion == "R" and compras:  # la compra con devolución no se borra
            compra = compras.pop(azar.randrange(len(compras)))
            v.reintegro(compra, (D(compra.monto) * azar.choice([10, 50]) / 100).quantize(D("0.01")))
        elif accion == "P":
            pendiente = pago_resumen_service._pendiente_hasta(db, v.tarjeta, v.moneda, v.vencs[resumen]).total
            if pendiente > 0:
                parte = (pendiente * azar.choice([30, 60, 100, 100]) / 100).quantize(D("0.01"))
                pagos.append(v.pagar(resumen, parte))
        elif accion == "X" and compras:
            v.borrar(compras.pop(azar.randrange(len(compras))))
        elif accion == "E" and pagos:
            pago = azar.choice(pagos)
            deuda, habia = v.deuda(), v.diferencia(pago)
            sube = D(azar.choice([1, 500, 5000, 30000, 120000]))
            v.editar(pago, D(pago.monto) + habia + sube)
            nueva = v.diferencia(pago) - habia
            assert nueva <= sube
            assert deuda - v.deuda() >= sube - nueva
            if nueva > 0:
                assert pago_resumen_service._pendiente_hasta(
                    db, v.tarjeta, v.moneda, pago.pago_resumen_vencimiento).total <= 0


# ---------------------------------------------------------------- 3. Presupuestos y avisos

@pytest.fixture
def mandados(monkeypatch):
    """Lo que saldría por WhatsApp de verdad."""
    lista = []
    monkeypatch.setattr(presupuesto_service, "puede_salir_por_whatsapp", lambda _n: True)
    monkeypatch.setattr(presupuesto_service, "enviar_whatsapp_template", lambda *a, **_k: lista.append(a[1]) or True)
    return lista


def con_whatsapp(db, e):  # noqa: F811
    e["usuario"].telefono = "5491100000000"
    config = obtener_configuracion(db, e["usuario"].id)
    config.presupuesto_umbral_1_whatsapp = config.presupuesto_umbral_2_whatsapp = True
    db.commit()


def avisos(db):  # noqa: F811
    return len(db.scalars(select(Notificacion).where(Notificacion.entidad_tipo == "presupuesto")).all())


def test_pagar_en_parte_no_avisa_y_terminar_de_pagar_avisa_una_vez(db, e, monkeypatch, mandados):  # noqa: F811
    v = Vida(db, e)
    hoy = v.vencs[OCTUBRE] - timedelta(days=3)
    fijar_hoy(monkeypatch, hoy)
    con_whatsapp(db, e)
    presu = crear(db, e, "Súper", [e["cat_alim"]], monto="50000")
    v.comprar(OCTUBRE, "60000")
    assert (avisos(db), usado(db, presu, hoy)) == (0, 0)
    pago = v.pagar(OCTUBRE, "10000", antes=3)
    v.editar(pago, "30000")
    assert (avisos(db), len(mandados), usado(db, presu, hoy)) == (0, 0, 0)
    resto = v.pagar(OCTUBRE, "30000", antes=3)
    assert (avisos(db), len(mandados), usado(db, presu, hoy)) == (1, 1, D(60000))
    v.editar(pago, "5000")
    assert (len(mandados), usado(db, presu, hoy)) == (1, 0)
    v.editar(pago, "30000")
    assert (avisos(db), len(mandados), usado(db, presu, hoy)) == (1, 1, D(60000))
    v.borrar(resto)
    assert (len(mandados), usado(db, presu, hoy)) == (1, 0)


def test_mirar_como_quedaria_no_avisa_y_guardar_avisa_una_vez(db, e, monkeypatch, mandados):  # noqa: F811
    """
    Una compra cargada tarde en un resumen ya pagado entra al subir el pago. Mientras la persona escribe el monto,
    la pantalla pregunta cómo quedaría: eso no puede mandar un WhatsApp.
    """
    v = Vida(db, e)
    hoy = v.vencs[OCTUBRE] - timedelta(days=3)
    fijar_hoy(monkeypatch, hoy)
    con_whatsapp(db, e)
    presu = crear(db, e, "Salud", [e["salud"]], monto="50000")
    v.comprar(OCTUBRE, "100000")
    pago = v.pagar(OCTUBRE, "100000", antes=3)
    v.comprar(OCTUBRE, "60000", cat=e["salud"])
    for monto in ("120000", "150000", "160000", "170000"):
        pago_resumen_editar_service.ver_pago(db, v.uid, pago.id, monto_total=D(monto))
    assert (avisos(db), mandados, usado(db, presu, hoy)) == (0, [], 0)
    v.editar(pago, "170000")
    assert (v.diferencia(pago), v.deuda()) == (D(10000), 0)
    assert (avisos(db), len(mandados), usado(db, presu, hoy)) == (1, 1, D(60000))


def test_borrar_un_pago_y_rehacer_los_otros_avisa_como_queda(db, e, monkeypatch, mandados):  # noqa: F811
    """El segundo pago sobraba: al borrar el primero la cubre entero, cuenta ese día y avisa una vez."""
    v = Vida(db, e)
    hoy = v.vencs[OCTUBRE] - timedelta(days=1)
    fijar_hoy(monkeypatch, hoy)
    con_whatsapp(db, e)
    presu = crear(db, e, "Súper", [e["cat_alim"]], monto="50000")
    compra = v.comprar(OCTUBRE, "60000")
    primero = v.pagar(OCTUBRE, "10000", antes=6)
    v.pagar(OCTUBRE, "50000", antes=2)
    assert (v.cuenta_el(compra), avisos(db)) == (v.vencs[OCTUBRE] - timedelta(days=2), 1)
    v.borrar(primero)
    assert (v.cuenta_el(compra), v.deuda(), usado(db, presu, hoy)) == (v.vencs[OCTUBRE], D(10000), 0)
    v.pagar(OCTUBRE, "10000", antes=1)
    assert (avisos(db), len(mandados), usado(db, presu, hoy)) == (1, 1, D(60000))


# ---------------------------------------------------------------- 4. Al azar

@pytest.mark.parametrize("semilla", range(30))
def test_vidas_al_azar(db, e, monkeypatch, semilla):  # noqa: F811
    """Compras en un pago y en cuotas, reintegros, pagos en parte, ediciones y borrados en cualquier orden."""
    fijar_hoy(monkeypatch, LEJOS)
    azar = random.Random(semilla)
    v = Vida(db, e, usd=semilla % 3 == 0)
    compras, pagos = [], []  # compras: [transacción, monto, reintegro]

    def controlar():
        comprado = sum((m - r for _c, m, r in compras), D(0))
        pagado = sum((D(p.monto) for p in pagos), D(0))
        de_mas = sum((v.diferencia(p) for p in pagos), D(0))
        assert v.salio() == pagado + de_mas
        assert v.deuda() == comprado - pagado
        assert v.gasto(*ANIO) == comprado + de_mas
        cuotas = v.cuotas()
        saldos = db.scalars(select(SaldoArrastradoTarjeta).where(
            SaldoArrastradoTarjeta.tarjeta_id == v.tarjeta.id)).all()
        for c in cuotas:
            pago = db.get(Transaccion, c.transaccion_pago_id) if c.transaccion_pago_id else None
            assert c.pagada == (pago is not None)
            fecha, venc = c.transaccion.fecha, c.fecha_vencimiento
            del_resumen = [o for o in cuotas if o.fecha_vencimiento == venc]
            suyos = [s for s in saldos if s.transaccion_origen_id == c.transaccion_pago_id
                     and s.fecha_vencimiento_resumen >= venc]
            if pago is None:
                assert fecha == venc
            elif not suyos:  # ese pago lo cubrió entero
                assert fecha == min(venc, pago.fecha)
            elif any(s.fecha_vencimiento_resumen == venc and s.monto_restante > 0 for s in suyos):
                assert fecha == venc  # todavía se debe
            elif all(o.pagada for o in del_resumen) and not any(
                s.monto_restante > 0 for s in saldos if s.fecha_vencimiento_resumen == venc
            ):
                assert min(venc, pago.fecha) <= fecha <= venc  # el día que se terminó de pagar

    for _paso in range(16):
        accion, resumen = azar.choice("CCCRPPPEEEFB"), azar.randrange(4)
        monto = D(azar.randint(1, 10_000_000)) / 100
        if accion == "C":
            cuotas = azar.choice([1, 1, 1, 3])
            monto = (monto / cuotas).quantize(D("0.01")) * cuotas
            if monto:
                compras.append([v.comprar(resumen, monto, dias=azar.randrange(12), cuotas=cuotas), monto, D(0)])
        elif accion == "R" and compras:
            elegida = azar.choice(compras)
            if elegida[2] == 0:
                elegida[2] = max(D("0.01"), (elegida[1] * azar.choice([5, 25, 90]) / 100).quantize(D("0.01")))
                v.reintegro(elegida[0], elegida[2])
        elif accion == "P":
            pendiente = pago_resumen_service._pendiente_hasta(db, v.tarjeta, v.moneda, v.vencs[resumen])
            if pendiente.total > 0 and not any(p.pago_resumen_vencimiento > v.vencs[resumen] for p in pagos):
                parte = (pendiente.total * azar.choice([1, 30, 60, 100, 115]) / 100).quantize(D("0.01")) or D("0.01")
                pagos.append(v.pagar(resumen, parte, antes=azar.choice([0, 0, 3, 9])))
        elif accion == "E" and pagos:
            pago = azar.choice(pagos)
            nuevo = ((D(pago.monto) + v.diferencia(pago)) * azar.choice([10, 60, 100, 130, 300]) / 100).quantize(D("0.01"))
            visto = pago_resumen_editar_service.ver_pago(db, v.uid, pago.id, monto_total=nuevo or D("0.01"))
            v.editar(pago, nuevo or D("0.01"))
            assert v.diferencia(pago) == visto.diferencia_monto
        elif accion == "F" and pagos:
            pago = azar.choice(pagos)
            v.editar(pago, fecha=pago.pago_resumen_vencimiento + timedelta(days=azar.choice([-8, -1, 0, 6])))
        elif accion == "B" and pagos:
            v.borrar(pagos.pop(azar.randrange(len(pagos))))
        controlar()
    while pagos:
        v.borrar(pagos.pop(azar.randrange(len(pagos))))
        controlar()
