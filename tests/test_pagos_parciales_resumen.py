"""
Pagos parciales seguidos del resumen de la tarjeta.

Regla: cada pago baja la deuda de la tarjeta exactamente en lo que se pagó, ni más ni menos.
La deuda es lo que falta pagar de las compras más los saldos que quedaron de resúmenes anteriores.
Al borrar un pago, todo vuelve a como estaba antes de ese pago.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import random
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.services import calendario_tarjeta_service, pago_resumen_service, transaccion_service
from app.services.resumen_tarjeta_service import calcular_resumen_actual
from app.utils.cuotas import monto_efectivo_cuota
from tests.reloj import fijar_hoy
from tests.test_pago_resumen_adelantado import db_fixture, setup_sqlite_compat

_ = (db_fixture, setup_sqlite_compat)  # fixtures compartidas

ARS, USD = Moneda.ARS, Moneda.USD
D = Decimal


@pytest.fixture(autouse=True)
def _hoy_fijo(monkeypatch):
    """Todos los pagos quedan en el pasado: mueven el saldo de la cuenta y no dependen del día real."""
    fijar_hoy(monkeypatch, date(2030, 6, 1))


class Caso:
    """Una tarjeta con sus resúmenes numerados desde 0, compras y pagos."""

    def __init__(self, db: Session, dia_cierre=29, dia_vencimiento=11, desde=date(2026, 9, 1)):
        self.db = db
        self.u = Usuario(
            id=uuid4(), email=f"parcial_{uuid4().hex[:8]}@argentum.com", auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO, estado=EstadoUsuario.ACTIVO, moneda_principal=ARS,
        )
        db.add(self.u)
        self.cuentas = {
            m: Billetera(
                id=uuid4(), usuario_id=self.u.id, nombre=f"Cuenta {m.value}", moneda=m,
                saldo_inicial=D("90000000"), saldo_actual=D("90000000"), es_efectivo=False, es_inversion=False,
                fecha_saldo=date(2020, 1, 1),
            )
            for m in (ARS, USD)
        }
        db.add_all(self.cuentas.values())
        self.cat = Categoria(id=uuid4(), nombre="Compras", tipo=TipoCategoria.EGRESO)
        banco = Categoria(id=uuid4(), nombre="Banco", tipo=TipoCategoria.EGRESO)
        db.add_all([self.cat, banco])
        db.flush()
        db.add(Subcategoria(id=uuid4(), categoria_id=banco.id, nombre="Tarjeta de crédito", orden=1, es_sistema=True))
        self.t = TarjetaCredito(
            id=uuid4(), usuario_id=self.u.id, billetera_id=self.cuentas[ARS].id, nombre="Visa 4242",
            red=RedTarjeta.VISA, moneda=ARS, dia_cierre=dia_cierre, dia_vencimiento=dia_vencimiento,
            estado=EstadoTarjeta.ACTIVA,
        )
        db.add(self.t)
        db.commit()
        hasta = date(desde.year + 1, desde.month, 1)
        self.vencs = [v for _, v in calendario_tarjeta_service.resumenes(self.t, desde, hasta)]

    def _tx(self, monto, moneda, fecha, **extra):
        tx = Transaccion(
            id=uuid4(), usuario_id=self.u.id, tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=moneda,
            fecha=fecha, descripcion="Compra", categoria_id=self.cat.id, metodo_pago=MetodoPago.CREDITO,
            billetera_id=self.cuentas[ARS].id, tarjeta_id=self.t.id, origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA, **extra,
        )
        self.db.add(tx)
        self.db.flush()
        return tx

    def compra(self, resumen: int, monto, moneda=ARS, cuotas=1, fecha=None):
        """Compra en cuotas iguales desde ese resumen. Con monto negativo es una devolución."""
        padre = self._tx(D(monto) * cuotas, moneda, fecha or self.vencs[resumen], es_padre_cuotas=True, es_cuota_hija=False)
        grupo = GrupoCuotas(
            id=uuid4(), usuario_id=self.u.id, transaccion_padre_id=padre.id, tarjeta_id=self.t.id,
            descripcion="Compra", monto_total=padre.monto, total_financiado=padre.monto,
            cantidad_cuotas=cuotas, moneda=moneda, primer_vencimiento=self.vencs[resumen],
        )
        self.db.add(grupo)
        self.db.flush()
        for n in range(cuotas):
            venc = self.vencs[resumen + n]
            hija = self._tx(monto, moneda, venc, es_padre_cuotas=False, es_cuota_hija=True, grupo_cuotas_id=grupo.id)
            self.db.add(Cuota(
                id=uuid4(), grupo_id=grupo.id, transaccion_id=hija.id, numero_cuota=n + 1,
                monto_proyectado=D(monto), fecha_vencimiento=venc, pagada=False,
            ))
        self.db.commit()

    def pagar(self, resumen: int, monto=None, moneda=ARS, **extra):
        cuenta = self.cuentas[ARS if extra.get("pesificar") else moneda]
        return pago_resumen_service.pagar_resumen_tarjeta(
            db=self.db, usuario_id=self.u.id, tarjeta_id=self.t.id, fecha_pago=self.vencs[resumen],
            fecha_resumen=self.vencs[resumen], monto=None if monto is None else D(monto), moneda=moneda,
            billetera_id=cuenta.id, **extra,
        )

    def borrar(self, pago):
        transaccion_service.eliminar_transaccion(self.db, self.u.id, pago.id)

    def saldos(self, moneda=ARS):
        """[(número de resumen, lo que falta)] de los saldos activos."""
        filas = (
            self.db.query(SaldoArrastradoTarjeta)
            .filter_by(tarjeta_id=self.t.id, moneda=moneda, estado=EstadoSaldoArrastrado.ACTIVO)
            .order_by(SaldoArrastradoTarjeta.fecha_vencimiento_resumen).all()
        )
        return [(self.vencs.index(s.fecha_vencimiento_resumen), D(s.monto_restante)) for s in filas]

    def deuda(self, moneda=ARS, hasta: int | None = None):
        """Compras sin pagar (hasta ese resumen) más saldos que quedaron."""
        cuotas = (
            self.db.query(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .filter(GrupoCuotas.tarjeta_id == self.t.id, GrupoCuotas.moneda == moneda, Cuota.pagada.is_(False)).all()
        )
        tope = self.vencs[-1 if hasta is None else hasta]
        return (
            sum((D(monto_efectivo_cuota(c)) for c in cuotas if c.fecha_vencimiento <= tope), D(0))
            + sum((m for _, m in self.saldos(moneda)), D(0))
        )

    def foto(self):
        self.db.expire_all()
        cuotas = (
            self.db.query(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .filter(GrupoCuotas.tarjeta_id == self.t.id).all()
        )
        return (
            self.saldos(ARS), self.saldos(USD), self.deuda(ARS), self.deuda(USD),
            sorted((str(c.id), c.pagada, str(c.transaccion_pago_id), c.transaccion.fecha) for c in cuotas),
            sorted((str(p.saldo_arrastrado_id), str(p.transaccion_pago_id), D(p.monto_aplicado))
                   for p in self.db.query(PagoSaldoArrastrado).all()),
            {m.value: D(b.saldo_actual) for m, b in self.cuentas.items()},
        )


# compras por resumen, pagos (resumen, monto) y los saldos que tienen que quedar al final
CASOS = {
    "ejemplo_del_reporte": (["100000", "100000"], [(0, "40000"), (1, "40000")], [(0, "20000"), (1, "100000")]),
    "tres_resumenes": (["100000"] * 3, [(0, "40000"), (1, "40000"), (2, "40000")], [(1, "80000"), (2, "100000")]),
    "cinco_pagos_iguales": (
        ["100000"] * 5, [(n, "10000") for n in range(5)],
        [(0, "50000"), (1, "100000"), (2, "100000"), (3, "100000"), (4, "100000")],
    ),
    "resumen_siguiente_sin_compras": (["100000", "0"], [(0, "40000"), (1, "40000")], [(0, "20000")]),
    "varios_meses_sin_compras": (
        ["100000", "0", "0", "0"], [(0, "10000"), (1, "10000"), (2, "10000"), (3, "10000")], [(0, "60000")],
    ),
    "cubre_justo_lo_anterior": (["100000", "100000"], [(0, "40000"), (1, "60000")], [(1, "100000")]),
    "cubre_lo_anterior_y_algo_mas": (["100000", "100000"], [(0, "40000"), (1, "100000")], [(1, "60000")]),
    "un_peso_menos_que_lo_anterior": (
        ["100000", "100000"], [(0, "40000"), (1, "59999")], [(0, "1"), (1, "100000")],
    ),
    "un_centavo": (["100", "100"], [(0, "99.99"), (1, "0.01")], [(1, "100")]),
    "dos_pagos_del_mismo_resumen": (
        ["100000", "100000"], [(0, "40000"), (0, "10000"), (1, "30000")], [(0, "20000"), (1, "100000")],
    ),
    "varios_pagos_del_segundo": (
        ["100000", "100000"], [(0, "40000"), (1, "40000"), (1, "30000"), (1, "5000")], [(1, "85000")],
    ),
    "se_saltea_un_mes": (["100000"] * 3, [(0, "40000"), (2, "50000")], [(0, "10000"), (2, "200000")]),
    "con_centavos": (
        ["33333.33", "77777.77", "0.05"], [(0, "11111.11"), (1, "2222.22"), (2, "0.01")],
        [(0, "19999.99"), (1, "77777.77"), (2, "0.05")],
    ),
    "termina_pagando_todo": (["100000", "100000"], [(0, "40000"), (1, "40000"), (1, None)], []),
    "paga_de_mas_al_final": (["100000", "100000"], [(0, "40000"), (1, "40000"), (1, "125000")], []),
}


@pytest.mark.parametrize("moneda", [ARS, USD], ids=["pesos", "dolares"])
@pytest.mark.parametrize("nombre", list(CASOS))
def test_pagos_parciales_seguidos(db: Session, nombre, moneda):
    compras, pagos, esperado = CASOS[nombre]
    caso = Caso(db)
    for n, monto in enumerate(compras):
        if D(monto):
            caso.compra(n, monto, moneda)
    fotos, hechos = [], []
    for resumen, monto in pagos:
        antes = caso.deuda(moneda, resumen)
        fotos.append(caso.foto())
        hechos.append(caso.pagar(resumen, monto, moneda))
        pagado = antes if monto is None else min(D(monto), antes)
        assert caso.deuda(moneda, resumen) == antes - pagado
    assert caso.saldos(moneda) == [(n, D(m)) for n, m in esperado]
    otra = USD if moneda == ARS else ARS
    assert caso.saldos(otra) == []

    # Se borran del último al primero: cada vez queda como antes de ese pago
    for pago, foto in zip(reversed(hechos), reversed(fotos)):
        caso.borrar(pago)
        assert caso.foto() == foto


def test_lo_que_muestra_la_tarjeta(db: Session, monkeypatch):
    """El ejemplo del reporte, mirado como lo ve la persona: debe 120.000."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    caso.pagar(0, "40000")
    pago = caso.pagar(1, "40000")
    fijar_hoy(monkeypatch, caso.vencs[1])
    resumen = calcular_resumen_actual(db, caso.t)
    assert resumen.fecha_vencimiento_proximo == caso.vencs[1]
    assert resumen.saldo_arrastrado_impago == D("120000")
    assert resumen.total_a_pagar_resumen_actual == D("120000")
    # Lo que contesta el pago: lo nuevo que queda y el total que se sigue debiendo
    assert pago.saldo_arrastrado_generado == D("100000")
    assert pago.saldo_arrastrado_restante == D("120000")


def test_segundo_pago_no_crea_saldo_si_no_hubo_compras(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.pagar(0, "40000")
    pago = caso.pagar(1, "40000")
    assert db.query(SaldoArrastradoTarjeta).count() == 1
    assert pago.saldo_arrastrado_generado is None
    assert pago.saldo_arrastrado_restante == D("20000")


@pytest.mark.parametrize("cierre,venc,desde", [
    (29, 11, date(2026, 11, 1)),   # cruza de año
    (20, 31, date(2026, 12, 1)),   # vence a fin de mes, pasa por febrero
    (15, 28, date(2027, 1, 1)),
    (25, 5, date(2028, 1, 1)),     # año bisiesto
    (31, 10, date(2026, 6, 1)),
])
def test_distintos_calendarios(db: Session, cierre, venc, desde):
    caso = Caso(db, cierre, venc, desde)
    for n in range(6):
        caso.compra(n, "50000")
    for n in range(6):
        caso.pagar(n, "20000")
        assert caso.deuda(ARS, n) == D("30000") * (n + 1)


def test_compra_en_cuotas(db: Session):
    caso = Caso(db)
    caso.compra(0, "10000", cuotas=6)
    for n in range(6):
        caso.pagar(n, "4000")
        assert caso.deuda(ARS, n) == D("6000") * (n + 1)
        assert caso.deuda(ARS) == D("60000") - D("4000") * (n + 1)


def test_pesos_y_dolares_no_se_mezclan(db: Session):
    caso = Caso(db)
    for n in range(3):
        caso.compra(n, "100000", ARS)
        caso.compra(n, "100", USD)
    caso.pagar(0, "40000", ARS)
    caso.pagar(0, "30", USD)
    caso.pagar(1, "40000", ARS)
    assert (caso.deuda(ARS, 1), caso.deuda(USD, 1)) == (D("120000"), D("170"))
    caso.pagar(1, "30", USD)
    assert (caso.deuda(ARS, 1), caso.deuda(USD, 1)) == (D("120000"), D("140"))
    assert caso.saldos(USD) == [(0, D("40")), (1, D("100"))]
    assert caso.saldos(ARS) == [(0, D("20000")), (1, D("100000"))]


def test_dolares_pagados_en_pesos(db: Session):
    caso = Caso(db)
    for n in range(3):
        caso.compra(n, "100", USD)
    for n in range(3):
        caso.pagar(n, "40", USD, pesificar=True, cotizacion_personalizada=D("1500"))
        assert caso.deuda(USD, n) == D("60") * (n + 1)
    assert caso.saldos(USD) == [(1, D("80")), (2, D("100"))]
    # Salieron de la cuenta en pesos 40 × 1.500 más 30% de percepción, tres veces
    db.refresh(caso.cuentas[ARS])
    assert D(caso.cuentas[ARS].saldo_actual) == D("90000000") - 3 * D("78000")


@pytest.mark.parametrize("moneda", [ARS, USD], ids=["pesos", "dolares"])
@pytest.mark.parametrize("pago,saldos,queda", [
    ("70000", [(1, "90000")], "90000"),
    ("40000", [(0, "20000"), (1, "100000")], "120000"),
    ("160000", [], "0"),
    (None, [], "0"),
])
def test_dos_resumenes_que_vencen_en_el_mismo_mes(db: Session, moneda, pago, saldos, queda):
    """Con vencimiento el 31, el de marzo pasa al 02/04 por el fin de semana y el de abril es el 30/04."""
    caso = Caso(db, 15, 31, date(2029, 1, 1))
    n = caso.vencs.index(date(2029, 4, 2))
    assert caso.vencs[n + 1] == date(2029, 4, 30)
    caso.compra(n, "100000", moneda)
    caso.compra(n + 1, "100000", moneda)
    caso.pagar(n, "40000", moneda)
    antes = caso.foto()
    hecho = caso.pagar(n + 1, pago, moneda)
    assert caso.deuda(moneda, n + 1) == D(queda)
    assert caso.saldos(moneda) == [(n + i, D(m)) for i, m in saldos]
    assert hecho.monto_diferencia is None  # nada se anota como cargo del banco
    caso.borrar(hecho)
    assert caso.foto() == antes


def test_cambia_el_dia_de_vencimiento_entre_dos_pagos(db: Session):
    """El saldo del 11/12 sigue siendo de ese resumen si la tarjeta pasa a vencer el 18."""
    caso = Caso(db)
    n = caso.vencs.index(date(2026, 12, 11))
    caso.compra(n, "100000")
    caso.pagar(n, "40000")
    caso.t.dia_vencimiento = 18
    db.commit()
    pago_resumen_service.pagar_resumen_tarjeta(
        db=db, usuario_id=caso.u.id, tarjeta_id=caso.t.id, fecha_pago=date(2026, 12, 14),
        fecha_resumen=date(2026, 12, 18), monto=D("10000"), billetera_id=caso.cuentas[ARS].id,
    )
    assert caso.saldos() == [(n, D("50000"))]
    assert db.query(SaldoArrastradoTarjeta).count() == 1


@pytest.mark.parametrize("devolucion,pago,queda", [
    ("-20000", "10000", "30000"),   # sin compras nuevas: la devolución baja lo que se debía
    ("-20000", "40000", "0"),       # paga todo lo que se le pide
    ("-20000", None, "0"),
    ("-20000", "39999.99", "0.01"),
])
def test_devolucion_mas_grande_que_las_compras(db: Session, devolucion, pago, queda):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.pagar(0, "40000")
    caso.compra(1, "5000")
    caso.compra(1, D(devolucion) - D("5000"))
    antes = caso.foto()
    assert caso.deuda(ARS, 1) == D("40000")
    hecho = caso.pagar(1, pago)
    assert caso.deuda(ARS, 1) == D(queda)
    assert caso.saldos() == ([(0, D(queda))] if D(queda) else [])
    caso.borrar(hecho)
    assert caso.foto() == antes


@pytest.mark.parametrize("semilla", range(40))
def test_muchas_combinaciones(db: Session, semilla):
    """Meses, compras, cuotas, monedas y pagos al azar, contra una cuenta aparte: compras menos pagos."""
    azar = random.Random(semilla)
    caso = Caso(
        db, azar.choice([5, 15, 20, 29, 31]), azar.choice([1, 10, 11, 28, 31]),
        date(azar.choice([2026, 2027, 2028]), azar.randint(1, 12), 1),
    )
    meses = azar.randint(3, 7)
    esperada = {ARS: [D(0)] * 12, USD: [D(0)] * 12}  # compras que vencen en cada resumen
    for _i in range(azar.randint(3, 10)):
        moneda, cuotas, resumen = azar.choice([ARS, ARS, USD]), azar.choice([1, 1, 1, 3]), azar.randrange(meses)
        monto = D(azar.randint(1, 20_000_000 if moneda == ARS else 50_000)) / 100
        caso.compra(resumen, monto, moneda, cuotas)
        for n in range(cuotas):
            esperada[moneda][resumen + n] += monto

    pagado, historia = {ARS: D(0), USD: D(0)}, []
    for resumen in range(meses):
        for moneda in (ARS, USD):
            for _i in range(azar.choice([0, 1, 1, 1, 2, 3])):
                debe = sum(esperada[moneda][:resumen + 1], D(0)) - pagado[moneda]
                antes = caso.foto()
                if debe <= 0:
                    with pytest.raises(HTTPException):
                        caso.pagar(resumen, "1", moneda)
                    db.rollback()
                    break
                monto = (debe * D(azar.choice([1, 5, 20, 40, 60, 95, 100])) / 100).quantize(D("0.01")) or D("0.01")
                historia.append((caso.pagar(resumen, monto, moneda), antes))
                pagado[moneda] += monto
                assert caso.deuda(moneda, resumen) == debe - monto
                assert all(m > 0 for _r, m in caso.saldos(moneda))

    db.expire_all()
    for moneda, cuenta in caso.cuentas.items():
        assert D(cuenta.saldo_actual) == D("90000000") - pagado[moneda]
    for hecho, antes in reversed(historia):
        caso.borrar(hecho)
        assert caso.foto() == antes
