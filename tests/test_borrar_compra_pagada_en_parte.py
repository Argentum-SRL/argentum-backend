"""
Borrar o cancelar una compra que ya entró en un pago del resumen.

Regla: la deuda de la tarjeta es lo comprado menos lo pagado, también después de borrar una compra de un
resumen pagado en parte. La plata de la cuenta no se mueve: el pago sigue siendo el mismo.
Qué pasa con lo que sobra de un pago cuando la compra borrada ya estaba pagada entera no se decide acá:
la deuda no baja de lo que se debe de las otras compras y no se usa en otro resumen.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.transaccion import Transaccion
from app.services import cuotas_service, reintegro_service, transaccion_service
from app.services.resumen_tarjeta_service import calcular_resumen_actual
from app.utils.cuotas import monto_efectivo_cuota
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


def comprar(caso: Caso, resumen: int, monto, moneda=ARS, cuotas=1):
    """Carga la compra y devuelve su id."""
    antes = {fila[0] for fila in caso.db.query(GrupoCuotas.transaccion_padre_id).all()}
    caso.compra(resumen, monto, moneda, cuotas)
    despues = {fila[0] for fila in caso.db.query(GrupoCuotas.transaccion_padre_id).all()}
    (nueva,) = despues - antes
    return nueva


def borrar_compra(caso: Caso, compra_id):
    transaccion_service.eliminar_transaccion(caso.db, caso.u.id, compra_id)
    caso.db.expire_all()


def plata(caso: Caso):
    caso.db.expire_all()
    return {m: D(b.saldo_actual) for m, b in caso.cuentas.items()}


# compras (resumen, monto, cuotas), pagos (resumen, monto), cuál compra se borra, saldos y deuda que quedan
CASOS = {
    "el_del_reporte": ([(0, "100000", 1), (0, "60000", 1)], [(0, "50000")], 1, [(0, "50000")], "50000"),
    "la_mas_grande": ([(0, "100000", 1), (0, "60000", 1)], [(0, "50000")], 0, [(0, "10000")], "10000"),
    "queda_justo": ([(0, "100000", 1), (0, "60000", 1)], [(0, "100000")], 1, [], "0"),
    "sobra_del_pago": ([(0, "100000", 1), (0, "60000", 1)], [(0, "130000")], 1, [], "0"),
    "era_la_unica": ([(0, "100000", 1)], [(0, "40000")], 0, [], "0"),
    "dos_pagos_del_mismo": (
        [(0, "100000", 1), (0, "60000", 1)], [(0, "50000"), (0, "30000")], 1, [(0, "20000")], "20000",
    ),
    "seguia_debiendo_al_mes_siguiente": (
        [(0, "100000", 1), (0, "60000", 1), (1, "80000", 1)], [(0, "50000"), (1, "120000")], 1,
        [(1, "10000")], "10000",
    ),
    "el_saldo_ya_estaba_pagado": (
        [(0, "100000", 1), (0, "60000", 1), (1, "80000", 1)], [(0, "50000"), (1, None)], 1, [], "0",
    ),
    "tres_meses": (
        [(0, "100000", 1), (0, "60000", 1), (1, "100000", 1), (2, "100000", 1)],
        [(0, "40000"), (1, "50000"), (2, "50000")], 1, [(1, "60000")], "160000",
    ),
    "la_del_segundo_mes": (
        [(0, "100000", 1), (1, "60000", 1), (1, "40000", 1)], [(0, "40000"), (1, "70000")], 1,
        [(1, "30000")], "30000",
    ),
    "en_cuotas_con_una_paga": (
        [(0, "100000", 1), (0, "60000", 3)], [(0, "50000")], 1, [(0, "50000")], "50000",
    ),
    "otra_en_cuotas_sigue": (
        [(0, "100000", 1), (0, "60000", 3)], [(0, "50000")], 0, [(0, "10000")], "130000",
    ),
    "pagadas_enteras_otra_en_cuotas": (
        [(0, "100000", 1), (0, "60000", 3)], [(0, "160000")], 0, [], "120000",
    ),
    "centavos": ([(0, "100.01", 1), (0, "60.55", 1)], [(0, "33.34")], 1, [(0, "66.67")], "66.67"),
    "un_centavo": ([(0, "0.01", 1), (0, "60", 1)], [(0, "0.01")], 1, [], "0"),
    "compra_todavia_impaga": (
        [(0, "100000", 1), (1, "60000", 1)], [(0, "50000")], 1, [(0, "50000")], "50000",
    ),
}


@MONEDAS
@pytest.mark.parametrize("nombre", list(CASOS))
def test_borrar_compra(db: Session, nombre, moneda):
    compras, pagos, cual, saldos, deuda = CASOS[nombre]
    caso = Caso(db)
    ids = [comprar(caso, r, m, moneda, n) for r, m, n in compras]
    hechos = [caso.pagar(r, m, moneda) for r, m in pagos]
    antes = plata(caso)
    borrar_compra(caso, ids[cual])
    assert caso.deuda(moneda) == D(deuda)
    assert caso.saldos(moneda) == [(n, D(m)) for n, m in saldos]
    assert plata(caso) == antes

    # Los pagos se pueden borrar después y todo vuelve a deberse, sin restos
    for hecho in reversed(hechos):
        caso.borrar(hecho)
    db.expire_all()
    quedan = [c for n, c in enumerate(compras) if n != cual]
    assert caso.deuda(moneda) == sum((D(m) * n for _r, m, n in quedan), D(0))
    assert db.query(SaldoArrastradoTarjeta).count() == 0
    assert db.query(PagoSaldoArrastrado).count() == 0


@MONEDAS
def test_borrar_y_volver_a_cargar_queda_igual(db: Session, moneda):
    """Se había cargado mal: se borra y se carga de nuevo con otro monto en el mismo resumen."""
    caso = Caso(db)
    comprar(caso, 0, "100000", moneda)
    mal = comprar(caso, 0, "60000", moneda)
    caso.pagar(0, "50000", moneda)
    borrar_compra(caso, mal)
    comprar(caso, 0, "6000", moneda)
    assert caso.deuda(moneda) == D("56000")


def test_lo_que_muestra_la_tarjeta(db: Session, monkeypatch):
    caso = Caso(db)
    comprar(caso, 0, "100000")
    segunda = comprar(caso, 0, "60000")
    caso.pagar(0, "50000")
    fijar_hoy(monkeypatch, caso.vencs[0])
    borrar_compra(caso, segunda)
    assert calcular_resumen_actual(db, caso.t).total_a_pagar_resumen_actual == D("50000")
    assert caso.pagar(0).monto_pagado == D("50000")
    assert caso.deuda() == D("0")


def test_borrar_desde_la_cuota(db: Session):
    """La lista muestra la cuota: borrarla ahí borra la compra completa y da lo mismo."""
    caso = Caso(db)
    comprar(caso, 0, "100000")
    segunda = comprar(caso, 0, "60000")
    caso.pagar(0, "50000")
    hija = db.query(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).filter(
        GrupoCuotas.transaccion_padre_id == segunda
    ).one()
    borrar_compra(caso, hija.transaccion_id)
    assert caso.deuda() == D("50000")


def test_no_mezcla_monedas(db: Session):
    caso = Caso(db)
    comprar(caso, 0, "100000", ARS)
    en_pesos = comprar(caso, 0, "60000", ARS)
    comprar(caso, 0, "100", USD)
    en_dolares = comprar(caso, 0, "60", USD)
    caso.pagar(0, "50000", ARS)
    caso.pagar(0, "50", USD)
    borrar_compra(caso, en_pesos)
    assert (caso.deuda(ARS), caso.deuda(USD)) == (D("50000"), D("110"))
    borrar_compra(caso, en_dolares)
    assert (caso.deuda(ARS), caso.deuda(USD)) == (D("50000"), D("50"))


def test_dolares_pagados_en_pesos(db: Session):
    caso = Caso(db)
    comprar(caso, 0, "100", USD)
    segunda = comprar(caso, 0, "60", USD)
    pago = caso.pagar(0, "50", USD, pesificar=True, cotizacion_personalizada=D("1500"))
    antes = plata(caso)
    borrar_compra(caso, segunda)
    assert caso.deuda(USD) == D("50")
    db.refresh(pago)
    assert (D(pago.monto), D(pago.monto_original)) == (D("97500"), D("50"))  # 1.500 más el 30%
    assert plata(caso) == antes


def test_no_toca_otra_tarjeta(db: Session):
    uno, otro = Caso(db), Caso(db)
    for caso in (uno, otro):
        comprar(caso, 0, "100000")
    borrada = comprar(uno, 0, "60000")
    for caso in (uno, otro):
        caso.pagar(0, "50000")
    foto = otro.foto()
    borrar_compra(uno, borrada)
    assert (uno.deuda(), otro.foto()) == (D("50000"), foto)


@MONEDAS
def test_pago_viejo_cargado_despues_que_uno_nuevo(db: Session, moneda):
    """
    Octubre 100.000 (pagados 10.000) y noviembre 80.000 (pagados 60.000). Después aparece otra compra de
    octubre de 60.000 y se pagan 50.000 de octubre. Sin esa compra se deben 60.000: ningún pago sobra.
    """
    caso = Caso(db)
    comprar(caso, 0, "100000", moneda)
    caso.pagar(0, "10000", moneda)
    comprar(caso, 1, "80000", moneda)
    caso.pagar(1, "60000", moneda)
    segunda = comprar(caso, 0, "60000", moneda)
    caso.pagar(0, "50000", moneda)
    assert caso.deuda(moneda) == D("120000")
    borrar_compra(caso, segunda)
    assert caso.deuda(moneda) == D("60000")


# ---------------------------------------------------------------- con reintegro

@MONEDAS
@pytest.mark.parametrize("pago,deuda", [("50000", "50000"), ("100000", "0"), (None, "0")])
def test_con_reintegro_en_el_resumen_pagado(db: Session, moneda, pago, deuda):
    """100.000 y 60.000 con 30.000 de devolución: la devolución se va con su compra."""
    caso = Caso(db)
    comprar(caso, 0, "100000", moneda)
    segunda = comprar(caso, 0, "60000", moneda)
    reintegro_service.registrar_o_actualizar_reintegro(
        db, caso.u.id, segunda, D("30000"), True, caso.vencs[0] - timedelta(days=20)
    )
    caso.pagar(0, pago, moneda)
    borrar_compra(caso, segunda)
    assert caso.deuda(moneda) == D(deuda)


@pytest.mark.parametrize("como", ["borrar", "cancelar"])
@pytest.mark.parametrize("pago,deuda", [("40000", "60000"), (None, "30000")])
def test_reintegro_pagado_de_una_compra_que_no_se_llego_a_pagar(db: Session, como, pago, deuda):
    """La devolución entró en un resumen y las cuotas empiezan en el siguiente: sin la compra, vuelve a deberse."""
    caso = Caso(db)
    comprar(caso, 0, "100000")
    segunda = comprar(caso, 1, "60000", ARS, 3)
    reintegro_service.registrar_o_actualizar_reintegro(
        db, caso.u.id, segunda, D("30000"), True, caso.vencs[0] - timedelta(days=20)
    )
    caso.pagar(0, pago)
    if como == "borrar":
        borrar_compra(caso, segunda)
    else:
        grupo = db.query(GrupoCuotas).filter_by(transaccion_padre_id=segunda).one()
        cuotas_service.cancelar_grupo(db, grupo.id, caso.u.id)
        assert db.get(Transaccion, segunda).reintegro_pago_id is None
    assert caso.deuda() == D(deuda)


def test_cancelar_con_una_cuota_paga_no_cambia_lo_pagado(db: Session):
    """La cuota que ya se pagó existió: cancelar solo saca las que faltan."""
    caso = Caso(db)
    comprar(caso, 0, "100000")
    segunda = comprar(caso, 0, "60000", ARS, 3)
    caso.pagar(0, "50000")
    grupo = db.query(GrupoCuotas).filter_by(transaccion_padre_id=segunda).one()
    cuotas_service.cancelar_grupo(db, grupo.id, caso.u.id)
    assert caso.deuda() == D("110000")


# ---------------------------------------------------------------- al azar

def mezclar(db: Session, semilla: int):
    """Compras, reintegros, pagos y compras borradas en cualquier orden. Solo borra si ningún pago queda sobrando."""
    azar = random.Random(semilla)
    caso = Caso(
        db, azar.choice([5, 15, 20, 29, 31]), azar.choice([1, 10, 11, 28, 31]),
        date(azar.choice([2026, 2027]), azar.randint(1, 12), 1),
    )
    vivas, pagos, borradas = {}, {ARS: [], USD: []}, 0

    def cuotas_de(moneda, sin=None):
        filas = db.query(Cuota, GrupoCuotas.transaccion_padre_id).join(
            GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id
        ).filter(GrupoCuotas.tarjeta_id == caso.t.id, GrupoCuotas.moneda == moneda).all()
        padres = {t.id: t.reintegro_de_id for t in db.query(Transaccion).filter_by(es_padre_cuotas=True).all()}
        return [
            (caso.vencs.index(c.fecha_vencimiento), D(monto_efectivo_cuota(c)))
            for c, padre in filas if sin is None or (padre != sin and padres[padre] != sin)
        ]

    def falta(moneda, sin=None):
        """Lo que se debe después de cada resumen."""
        cuotas = cuotas_de(moneda, sin)
        return [
            sum((m for r, m in cuotas if r <= n), D(0)) - sum((m for r, m in pagos[moneda] if r <= n), D(0))
            for n in range(len(caso.vencs))
        ]

    def cuotas_del_reintegro(compra):
        return db.query(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).join(
            Transaccion, GrupoCuotas.transaccion_padre_id == Transaccion.id
        ).filter(Transaccion.reintegro_de_id == compra).all()

    def pagada_entera(compra):
        """Entró en un pago que no dejó nada sin pagar: sin la compra, ese pago queda sobrando."""
        propias = db.query(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).filter(
            GrupoCuotas.transaccion_padre_id == compra
        ).all()
        de_pagos = {c.transaccion_pago_id for c in propias if c.transaccion_pago_id}
        con_saldo = {f[0] for f in db.query(SaldoArrastradoTarjeta.transaccion_origen_id).all()}
        return bool(de_pagos - con_saldo)

    for _paso in range(azar.randint(12, 26)):
        accion, moneda, resumen = azar.choice("CCCPPPBBR"), azar.choice([ARS, ARS, USD]), azar.randrange(5)
        db.expire_all()
        if accion == "C":
            compra = comprar(caso, resumen, D(azar.randint(100, 1_000_000)) / 100, moneda, azar.choice([1, 1, 3]))
            vivas[compra] = moneda
        elif accion == "R" and vivas:
            compra = db.get(Transaccion, azar.choice(list(vivas)))
            if any(c.transaccion_pago_id for c in cuotas_del_reintegro(compra.id)):
                continue  # Corregir un reintegro que ya entró en un pago es otro tema
            monto = (D(compra.monto) * azar.choice([10, 30, 50]) / 100).quantize(D("0.01"))
            reintegro_service.registrar_o_actualizar_reintegro(
                db, caso.u.id, compra.id, monto, True, compra.fecha - timedelta(days=azar.randint(0, 25))
            )
        elif accion == "P":
            debe = caso.deuda(moneda, resumen)
            if debe <= 0 or any(r > resumen for r, _m in caso.saldos(moneda)):
                continue
            monto = (debe * D(azar.choice([1, 5, 20, 40, 60, 95, 100])) / 100).quantize(D("0.01")) or D("0.01")
            caso.pagar(resumen, monto, moneda)
            pagos[moneda].append((resumen, monto))
        elif accion == "B" and vivas:
            compra = azar.choice(list(vivas))
            if min(falta(vivas[compra], sin=compra)) < 0 or pagada_entera(compra):
                continue
            antes = plata(caso)
            borrar_compra(caso, compra)
            del vivas[compra]
            borradas += 1
            assert plata(caso) == antes
        for cada in (ARS, USD):
            assert caso.deuda(cada) == falta(cada)[-1]
            assert all(m > 0 for _r, m in caso.saldos(cada))
    return borradas


# 129, 1074 y 1253: un pago de un resumen viejo cargado después que el de uno más nuevo
@pytest.mark.parametrize("semilla", [*range(40), 129, 1074, 1253])
def test_cualquier_orden(db: Session, semilla):
    mezclar(db, semilla)
