"""
Borrar un pago del resumen cuando hay otros después, y compras cargadas tarde en un resumen pagado en parte.

Regla: la deuda de la tarjeta es siempre lo comprado menos los pagos que siguen cargados, en cualquier orden
en que se cargue o se borre. Borrar un pago devuelve a la deuda justo ese pago.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import random

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.services.resumen_tarjeta_service import calcular_resumen_actual
from tests.reloj import fijar_hoy
from tests.test_pago_resumen_adelantado import db_fixture, setup_sqlite_compat
from tests.test_pagos_parciales_resumen import ARS, USD, Caso, _hoy_fijo

_ = (db_fixture, setup_sqlite_compat, _hoy_fijo)  # fixtures compartidas
D = Decimal
MONEDAS = pytest.mark.parametrize("moneda", [ARS, USD], ids=["pesos", "dolares"])



@pytest.fixture(autouse=True)
def _indice_como_en_postgres(setup_sqlite_compat, db):
    """En PostgreSQL el índice único es solo de los saldos activos; SQLite lo crea para todos."""
    nombre = "uq_saldos_arrastrados_tarjeta_resumen_moneda_activo"
    db.execute(text(f"DROP INDEX {nombre}"))
    db.execute(text(
        f"CREATE UNIQUE INDEX {nombre} ON saldos_arrastrados_tarjeta "
        "(tarjeta_id, fecha_vencimiento_resumen, moneda) WHERE estado = 'activo'"
    ))
    db.commit()


# ---------------------------------------------------------------- borrar un pago que no es el último

# compras por resumen, pagos, cuál se borra, saldos que quedan y deuda total
BORRAR = {
    "ejemplo": (["100000", "100000"], [(0, "40000"), (1, "40000")], 0, [(0, "60000")], "160000"),
    "mismo_resumen": (["100000"], [(0, "40000"), (0, "30000")], 0, [(0, "70000")], "70000"),
    "el_del_medio": (["100000"] * 3, [(0, "40000"), (1, "40000"), (2, "40000")], 1, [(0, "20000")], "220000"),
    "el_primero_de_tres": (["100000"] * 3, [(0, "40000"), (1, "40000"), (2, "40000")], 0, [(0, "20000")], "220000"),
    "el_segundo_cubria_todo": (["100000", "100000"], [(0, "40000"), (1, "160000")], 0, [(1, "40000")], "40000"),
    "sin_compras_despues": (["100000", "0"], [(0, "40000"), (1, "60000")], 0, [(0, "40000")], "40000"),
    "centavos": (["100.01", "50"], [(0, "33.33"), (1, "0.01")], 0, [(0, "100")], "150"),
}


@MONEDAS
@pytest.mark.parametrize("nombre", list(BORRAR))
def test_borrar_un_pago_que_no_es_el_ultimo(db: Session, nombre, moneda):
    compras, pagos, cual, saldos, deuda = BORRAR[nombre]
    caso = Caso(db)
    for n, monto in enumerate(compras):
        if D(monto):
            caso.compra(n, monto, moneda)
    inicio = caso.foto()
    hechos = [caso.pagar(r, m, moneda) for r, m in pagos]
    caso.borrar(hechos.pop(cual))
    assert caso.deuda(moneda) == D(deuda)
    assert caso.saldos(moneda) == [(n, D(m)) for n, m in saldos]
    for hecho in hechos:
        caso.borrar(hecho)
    assert caso.foto() == inicio


@MONEDAS
def test_segundo_pago_informa_todo_lo_que_se_debe(db: Session, moneda):
    """El segundo pago de un resumen también cuenta lo que quedó de los resúmenes anteriores."""
    caso = Caso(db)
    caso.compra(0, "100000", moneda)
    caso.compra(1, "100000", moneda)
    for resumen, monto, queda in ((0, "40000", "60000"), (1, "10000", "150000"), (1, "35000", "115000")):
        assert caso.pagar(resumen, monto, moneda).saldo_arrastrado_restante == D(queda)
        assert caso.deuda(moneda, resumen) == D(queda)


def test_borrar_y_volver_a_cargar_el_primer_pago(db: Session):
    """Lo más común: el primer pago estaba mal cargado. Se borra y se carga de nuevo en el mismo resumen."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    primero = caso.pagar(0, "40000")
    caso.pagar(1, "40000")
    caso.borrar(primero)
    caso.pagar(0, "45000")
    assert caso.deuda() == D("115000")
    assert caso.saldos() == [(0, D("15000"))]


def test_borrar_un_pago_suelto_no_toca_los_demas(db: Session):
    """Dos resúmenes pagados enteros: borrar el primero deja el segundo pagado por su pago."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "50000")
    primero, segundo = caso.pagar(0), caso.pagar(1)
    caso.borrar(primero)
    assert caso.deuda() == D("100000")
    pagadas = db.query(Cuota).filter(Cuota.pagada.is_(True)).all()
    assert [c.transaccion_pago_id for c in pagadas] == [segundo.id]
    assert caso.saldos() == []


def test_borrar_no_mezcla_monedas(db: Session):
    caso = Caso(db)
    for n in (0, 1):
        caso.compra(n, "100000", ARS)
        caso.compra(n, "100", USD)
    primero = caso.pagar(0, "40000", ARS)
    caso.pagar(0, "30", USD)
    caso.pagar(1, "40000", ARS)
    caso.pagar(1, "30", USD)
    antes = caso.saldos(USD)
    caso.borrar(primero)
    assert (caso.deuda(ARS), caso.deuda(USD)) == (D("160000"), D("140"))
    assert caso.saldos(USD) == antes


def test_borrar_dolares_pagados_en_pesos(db: Session):
    caso = Caso(db)
    caso.compra(0, "100", USD)
    caso.compra(1, "100", USD)
    pagos = [
        caso.pagar(n, "40", USD, pesificar=True, cotizacion_personalizada=D("1500")) for n in (0, 1)
    ]
    caso.borrar(pagos[0])
    assert caso.deuda(USD) == D("160")
    db.refresh(caso.cuentas[ARS])
    assert D(caso.cuentas[ARS].saldo_actual) == D("90000000") - D("78000")


def test_borrar_el_que_termino_de_pagar_con_otro_saldo_despues(db: Session):
    """Un solo saldo activo por resumen: si vuelve el viejo y ya había otro nuevo, no pueden quedar los dos."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.pagar(0, "40000")
    termino = caso.pagar(0, "60000")
    caso.compra(0, "10000")
    caso.pagar(0, "4000")
    assert caso.deuda() == D("6000")
    caso.borrar(termino)
    assert caso.deuda() == D("66000")
    assert len(caso.saldos()) == 1


# ---------------------------------------------------------------- compra cargada tarde

@MONEDAS
@pytest.mark.parametrize("pago,queda,de_mas", [
    ("70000", "0", None), (None, "0", None), ("65000", "5000", None), ("60000", "10000", None),
    ("20000", "50000", None), ("75000", "0", "5000"),
])
def test_compra_tarde_en_un_resumen_pagado_en_parte(db: Session, moneda, pago, queda, de_mas):
    """Compras 100.000, pago 40.000, aparece una compra de 10.000: se deben 70.000 y se pueden pagar los 70.000."""
    caso = Caso(db)
    caso.compra(0, "100000", moneda)
    caso.pagar(0, "40000", moneda)
    caso.compra(0, "10000", moneda)
    antes = caso.foto()
    assert caso.deuda(moneda) == D("70000")
    hecho = caso.pagar(0, pago, moneda)
    assert caso.deuda(moneda) == D(queda)
    assert hecho.monto_diferencia == (D(de_mas) if de_mas else None)
    caso.borrar(hecho)
    assert caso.foto() == antes


def test_lo_que_muestra_es_lo_que_se_paga(db: Session, monkeypatch):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.pagar(0, "40000")
    caso.compra(0, "10000")
    fijar_hoy(monkeypatch, caso.vencs[0])
    muestra = calcular_resumen_actual(db, caso.t).total_a_pagar_resumen_actual
    assert muestra == D("70000")
    assert caso.pagar(0).monto_pagado == muestra
    assert calcular_resumen_actual(db, caso.t).total_a_pagar_resumen_actual == D("0")


@pytest.mark.parametrize("pago,queda", [("50000", "0"), ("20000", "30000"), (None, "0")])
def test_devolucion_tarde(db: Session, pago, queda):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.pagar(0, "40000")
    caso.compra(0, "-10000")
    antes = caso.foto()
    hecho = caso.pagar(0, pago)
    assert caso.deuda() == D(queda)
    caso.borrar(hecho)
    assert caso.foto() == antes


def test_compra_tarde_que_no_se_llega_a_pagar_pasa_al_siguiente(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.pagar(0, "40000")
    caso.compra(0, "10000")
    caso.pagar(0, "20000")
    caso.compra(1, "30000")
    assert caso.deuda(ARS, 1) == D("80000")
    caso.pagar(1, "45000")
    assert caso.deuda(ARS, 1) == D("35000")
    caso.pagar(1)
    assert caso.deuda() == D("0") and caso.saldos() == []


# ---------------------------------------------------------------- todo junto, al azar

def mezclar(db: Session, semilla: int):
    """Compras, devoluciones, pagos y borrados en cualquier orden, contra una cuenta aparte."""
    azar = random.Random(semilla)
    caso = Caso(
        db, azar.choice([5, 15, 20, 29, 31]), azar.choice([1, 10, 11, 28, 31]),
        date(azar.choice([2026, 2027, 2028]), azar.randint(1, 12), 1),
    )
    comprado, vivos, pagos = {ARS: D(0), USD: D(0)}, [], []

    def controlar():
        for moneda in (ARS, USD):
            pagado = sum((m for _p, mon, m in vivos if mon == moneda), D(0))
            assert caso.deuda(moneda) == comprado[moneda] - pagado
            assert all(m > 0 for _r, m in caso.saldos(moneda))
        db.expire_all()
        for moneda, cuenta in caso.cuentas.items():
            assert D(cuenta.saldo_actual) == D("90000000") - sum((m for _p, mon, m in vivos if mon == moneda), D(0))

    for _paso in range(azar.randint(8, 22)):
        accion, moneda, resumen = azar.choice("CCCPPPPB"), azar.choice([ARS, ARS, USD]), azar.randrange(5)
        if accion == "C":
            cuotas = azar.choice([1, 1, 3])
            monto = D(azar.randint(1, 1_000_000)) / 100
            if azar.random() < 0.15:
                monto = -monto / 10 if azar.random() < 0.5 else -monto
                monto = monto.quantize(D("0.01")) or D("-0.01")
            caso.compra(resumen, monto, moneda, cuotas)
            comprado[moneda] += monto * cuotas
        elif accion == "P":
            debe = caso.deuda(moneda, resumen)
            if debe <= 0 or any(r > resumen for r, _m in caso.saldos(moneda)):
                continue
            monto = (debe * D(azar.choice([1, 5, 20, 40, 60, 95, 100])) / 100).quantize(D("0.01")) or D("0.01")
            hecho = caso.pagar(resumen, monto, moneda)
            assert hecho.monto_diferencia is None
            assert caso.deuda(moneda, resumen) == debe - monto
            assert D(hecho.saldo_arrastrado_restante or 0) == debe - monto
            pagos.append(hecho.id)
            vivos.append((hecho, moneda, monto))
        elif vivos:
            caso.borrar(vivos.pop(azar.randrange(len(vivos)))[0])
        controlar()

    azar.shuffle(vivos)
    while vivos:
        caso.borrar(vivos.pop()[0])
        controlar()
    # Solo lo de esta tarjeta: en PostgreSQL la base la comparten otros tests.
    assert db.query(SaldoArrastradoTarjeta).filter_by(tarjeta_id=caso.t.id).count() == 0
    assert db.query(PagoSaldoArrastrado).filter(PagoSaldoArrastrado.transaccion_pago_id.in_(pagos)).count() == 0
    for cuota in db.query(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).filter(GrupoCuotas.tarjeta_id == caso.t.id):
        assert (cuota.pagada, cuota.transaccion_pago_id, cuota.transaccion.fecha) == (False, None, cuota.fecha_vencimiento)


@pytest.mark.parametrize("semilla", range(40))
def test_cualquier_orden(db: Session, semilla):
    mezclar(db, semilla)
