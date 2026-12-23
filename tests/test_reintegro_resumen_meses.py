"""
tests/test_reintegro_resumen_meses.py — El reintegro con tarjeta cambiando de mes y de resumen
(pedido de Sebastián, 23/12/2026: "cambiando meses, resúmenes y demás para ver si cierra").

La cuenta que tiene que cerrar: al terminar de pagar todos los resúmenes, lo pagado es igual a las
compras menos el reintegro, descontado UNA sola vez, haya pasado lo que haya pasado en el medio.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random

from dateutil.relativedelta import relativedelta
from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import Transaccion
from app.services import calendario_tarjeta_service, resumen_tarjeta_service, transaccion_service
from tests.test_reintegro_resumen_pagado import (  # noqa: F401  (fixtures compartidas)
    Caso,
    billetera_ars_fixture,
    caso_fixture,
    categoria_fixture,
    db_fixture,
    setup_sqlite_compat,
    tarjeta_fixture,
    usuario_fixture,
)

COMPRA = Decimal("100000")
REINTEGRO = Decimal("25000")
# (día de cierre, día de vencimiento): vence el mes siguiente, el mismo mes y a fin de mes.
FECHAS_TARJETA = [(22, 4), (5, 20), (31, 10)]


class Meses(Caso):
    """Una compra de 100.000 por resumen, de octubre de 2025 a octubre de 2026."""

    def preparar(self, dia_cierre, dia_vencimiento):
        self.tarjeta.dia_cierre, self.tarjeta.dia_vencimiento = dia_cierre, dia_vencimiento
        self.billetera.saldo_actual = self.billetera.saldo_inicial = Decimal("100000000")
        self.billetera.fecha_saldo = date(2025, 1, 1)
        self.db.commit()
        self.resumenes = calendario_tarjeta_service.resumenes(
            self.tarjeta, date(2025, 10, 1), date(2026, 10, 1))
        assert len(self.resumenes) == 13 and len({v for _, v in self.resumenes}) == 13
        self.compras = [self.comprar(str(COMPRA), c - timedelta(days=3)) for c, _ in self.resumenes]
        for (_, v), compra in zip(self.resumenes, self.compras):
            assert self.total(v) == COMPRA, (v, compra.fecha)

    def pagar_mes(self, i, **kw):
        venc = self.resumenes[i][1]
        return self.pagar(venc, venc - timedelta(days=1), **kw)

    def foto(self) -> dict:
        """Lo que se debe de cada resumen."""
        return {v: sum((c.monto_proyectado for c in self.cuotas() if c.fecha_vencimiento == v and not c.pagada),
                       Decimal("0")) for _, v in self.resumenes}

    def cuotas(self) -> list[Cuota]:
        self.db.expire_all()
        return list(self.db.scalars(select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
            GrupoCuotas.tarjeta_id == self.tarjeta.id)).all())

    def pagado(self) -> Decimal:
        self.db.expire_all()
        return sum((t.monto for t in self.db.scalars(select(Transaccion).where(
            Transaccion.pago_resumen_vencimiento.is_not(None))).all()), Decimal("0"))


@pytest.fixture(name="meses")
def meses_fixture(caso: Caso) -> Meses:
    return Meses(caso.db, caso.usuario, caso.billetera, caso.tarjeta, caso.categoria)


def _tocar(m: Meses, compra, como: str, fecha: date, otra_fecha: date) -> None:
    """Las formas de corregir un reintegro sin cambiarle el monto."""
    if como == "quitar y cargar":
        m.quitar(compra)
        m.cargar(compra, fecha=fecha)
    elif como == "quitar y cargar otro mes":
        m.quitar(compra)
        m.cargar(compra, fecha=otra_fecha)
    elif como == "cambiar y volver":
        m.cargar(compra, "60000", fecha=otra_fecha)
        m.cargar(compra, fecha=fecha)
    else:  # pendiente y recibido
        m.cargar(compra, recibido=False)
        m.cargar(compra, fecha=otra_fecha)


COMO = ["quitar y cargar", "quitar y cargar otro mes", "cambiar y volver", "pendiente y recibido"]


@pytest.mark.parametrize("como", COMO)
@pytest.mark.parametrize("tarde", [0, 1, 3])
@pytest.mark.parametrize("fechas", FECHAS_TARJETA)
def test_rm1_cada_mes_pagado(meses: Meses, fechas, tarde, como):
    """
    RM1: el reintegro llega en el mismo resumen que la compra, uno después o tres después. Se
    corrige cuando ese resumen ya está pagado, con los siguientes abiertos, y se paga todo hasta el
    final. Se recorren compras de octubre a junio (cruza el año y febrero), una por vez.
    """
    meses.preparar(*fechas)
    meses_de_compra = [0, 2, 4, 8]
    for i in range(13):
        for j in meses_de_compra:
            if i == j + tarde:
                meses.cargar(meses.compras[j], fecha=meses.resumenes[i][0] - timedelta(days=2))
        con_reintegro = [j for j in meses_de_compra if i == j + tarde]
        pago = meses.pagar_mes(i)
        assert pago.monto == COMPRA - REINTEGRO * len(con_reintegro)
        antes = meses.foto()
        for j in con_reintegro:
            fecha = meses.resumenes[i][0] - timedelta(days=2)
            _tocar(meses, meses.compras[j], como, fecha, fecha + relativedelta(months=2))
            venc, monto, pagada, pago_id = meses.donde(meses.compras[j])
            assert (venc, monto, pagada, pago_id) == (meses.resumenes[i][1], -REINTEGRO, True, pago.id)
        assert meses.foto() == antes
    assert meses.sin_pagar() == 0
    assert meses.pagado() == COMPRA * 13 - REINTEGRO * 4
    assert meses.saldo() == Decimal("100000000") - meses.pagado()


@pytest.mark.parametrize("fechas", FECHAS_TARJETA)
def test_rm2_abierto_o_cerrado_sin_pagar(meses: Meses, fechas):
    """
    RM2: si el resumen no se pagó (abierto o ya cerrado), el reintegro sigue a su fecha: se mueve
    de resumen al cambiarla, se descuenta una sola vez y al final todo cierra.
    """
    meses.preparar(*fechas)
    compra = meses.compras[2]
    for destino in (2, 3, 5, 2, 4):
        meses.cargar(compra, fecha=meses.resumenes[destino][0] - timedelta(days=2))
        assert meses.donde(compra) == (meses.resumenes[destino][1], -REINTEGRO, False, None)
        meses.quitar(compra)
        assert meses.sin_pagar() == COMPRA * 13
        meses.cargar(compra, fecha=meses.resumenes[destino][0] - timedelta(days=2))
        assert meses.sin_pagar() == COMPRA * 13 - REINTEGRO
    pagos = [meses.pagar_mes(i).monto for i in range(13)]
    assert pagos == [COMPRA - (REINTEGRO if i == 4 else 0) for i in range(13)]


def test_rm3_de_un_resumen_a_otro_y_vuelta(meses: Meses):
    """
    RM3: pagado en noviembre, la persona lo pasa al siguiente; ese se paga y lo pasa otra vez; y
    lo vuelve al último pagado. En cada paso se mueve solo ese reintegro.
    """
    meses.preparar(22, 4)
    compra = meses.compras[0]
    meses.cargar(compra, fecha=compra.fecha)
    assert meses.pagar_mes(0).monto == COMPRA - REINTEGRO
    for i in (1, 2, 3):
        antes = meses.foto()
        meses.cargar(compra, fecha=compra.fecha, resumen="siguiente")
        venc = meses.resumenes[i][1]
        assert meses.donde(compra) == (venc, -REINTEGRO, False, None)
        assert meses.foto() == {**antes, venc: antes[venc] - REINTEGRO}
        meses.cargar(compra, fecha=compra.fecha, resumen="pagado")
        assert meses.foto() == antes
        meses.cargar(compra, fecha=compra.fecha, resumen="siguiente")
        pago = meses.pagar_mes(i)
        assert pago.monto == COMPRA - REINTEGRO
        meses.quitar(compra)
        meses.cargar(compra, fecha=compra.fecha)
        assert meses.donde(compra) == (venc, -REINTEGRO, True, pago.id)
    assert meses.pagar_mes(4).monto == COMPRA


def test_rm4_el_banco_lo_devolvio_en_el_siguiente(meses: Meses):
    """
    RM4: el caso real de pasarlo: el banco cobró los 100.000 y devolvió los 25.000 un mes después.
    Se borra el pago, se pasa el reintegro de fecha y se paga de nuevo: cierra al centavo.
    """
    meses.preparar(22, 4)
    compra = meses.compras[3]
    meses.cargar(compra, fecha=compra.fecha)
    for i in range(3):
        meses.pagar_mes(i)
    pago = meses.pagar_mes(3)
    assert pago.monto == COMPRA - REINTEGRO
    transaccion_service.eliminar_transaccion(meses.db, meses.usuario.id, pago.id)
    meses.cargar(compra, fecha=meses.resumenes[4][0] - timedelta(days=2))
    pagos = [meses.pagar_mes(i).monto for i in range(3, 13)]
    assert pagos == [COMPRA, COMPRA - REINTEGRO] + [COMPRA] * 8
    assert meses.pagado() == COMPRA * 13 - REINTEGRO


@pytest.mark.parametrize("quien", ["antes", "despues"])
def test_rm5_lo_que_muestra_la_tarjeta(meses: Meses, monkeypatch, quien):
    """RM5: la pantalla de la tarjeta, mirada antes y después del vencimiento, no cambia."""
    meses.preparar(22, 4)
    compra = meses.compras[5]
    meses.cargar(compra, fecha=compra.fecha)
    for i in range(6):
        meses.pagar_mes(i)
    venc = meses.resumenes[5][1]
    hoy = venc - timedelta(days=1) if quien == "antes" else venc + timedelta(days=5)
    monkeypatch.setattr(resumen_tarjeta_service, "hoy_argentina", lambda: hoy)

    def pantalla():
        meses.db.expire_all()
        r = resumen_tarjeta_service.calcular_resumen_actual(
            meses.db, meses.db.get(TarjetaCredito, meses.tarjeta.id))
        return (r.total_a_pagar_resumen_actual, r.total_original_resumen_actual,
                r.total_comprometido_resumen_siguiente, r.total_deuda_vencida_anterior,
                r.pago_minimo_estimado, [(a.mes, a.total, a.pagado) for a in r.resumenes_anteriores],
                [(f.mes, f.total) for f in r.resumenes_futuros])

    antes = pantalla()
    assert antes[0] == (0 if quien == "antes" else COMPRA) and antes[3] == 0
    for como in COMO:
        _tocar(meses, compra, como, compra.fecha, compra.fecha + relativedelta(months=3))
        assert pantalla() == antes


def test_rm6_cambian_las_fechas_de_la_tarjeta(meses: Meses, monkeypatch):
    """RM6: si después de pagar cambian el cierre y el vencimiento, tampoco se descuenta otra vez."""
    meses.preparar(22, 4)
    compra = meses.compras[1]
    meses.cargar(compra, fecha=compra.fecha)
    meses.pagar_mes(0)
    pago = meses.pagar_mes(1)
    meses.tarjeta.dia_cierre, meses.tarjeta.dia_vencimiento = 15, 27
    meses.db.commit()
    debe = meses.sin_pagar()
    for como in COMO:
        _tocar(meses, compra, como, compra.fecha, compra.fecha + relativedelta(months=2))
        assert meses.donde(compra) == (meses.resumenes[1][1], -REINTEGRO, True, pago.id)
        assert meses.sin_pagar() == debe


@pytest.mark.parametrize("semilla", range(30))
def test_rm7_un_ano_al_azar(meses: Meses, semilla):
    """
    RM7: un año entero al azar: reintegros de varias compras que se cargan, cambian, quitan y
    pasan de resumen; resúmenes pagados a tiempo, juntos, en parte o borrados y vueltos a pagar.
    Sin elegir "siguiente", ningún pago descuenta un reintegro que otro pago vigente ya descontó.
    """
    azar = random.Random(semilla)
    meses.preparar(*azar.choice(FECHAS_TARJETA))
    elige = semilla % 3 == 0  # en un tercio de las corridas la persona también pasa de resumen
    descontado: dict = {c.id: {} for c in meses.compras}  # compra -> {pago: monto que descontó}
    pasadas = {c.id: 0 for c in meses.compras}
    pagos: list = []
    proximo = 0

    def pagar(hasta, en_parte=False):
        nonlocal proximo
        venc = meses.resumenes[hasta][1]
        debe = sum((c.monto_proyectado for c in meses.cuotas() if not c.pagada and c.fecha_vencimiento <= venc),
                   Decimal("0"))
        arrastre = sum((s.monto_restante for s in meses.db.scalars(select(SaldoArrastradoTarjeta).where(
            SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO)).all()), Decimal("0"))
        if debe + arrastre <= 0:
            with pytest.raises(HTTPException):
                meses.pagar(venc, venc - timedelta(days=1))
            return False
        # En parte: cubre lo que se arrastraba y 40.000 más, si no llega al total.
        monto = arrastre + 40000 if en_parte and debe > 40000 else None
        pago = meses.pagar(venc, venc - timedelta(days=1), monto=monto)
        assert pago.monto == (monto or debe + arrastre)
        pagos.append((pago.id, proximo))
        proximo = hasta + 1
        for compra in meses.compras:
            for c in meses.cuotas_reintegro(compra):
                if c.transaccion_pago_id == pago.id:
                    descontado[compra.id][pago.id] = -c.monto_proyectado
        return True

    for _ in range(45):
        paso = azar.choice(["cargar"] * 5 + ["quitar"] * 3 + ["pendiente", "pagar", "pagar", "borrar pago"]
                           + (["siguiente", "pagado"] if elige else []))
        compra = azar.choice(meses.compras[:max(proximo, 1) + 1])
        if paso == "pagar" and proximo < 12:
            hasta = min(proximo + azar.choice([0, 0, 0, 1]), 12)
            pagar(hasta, azar.choice([False, False, True]))
            continue
        if paso == "borrar pago" and pagos:
            pago_id, proximo = pagos.pop()
            transaccion_service.eliminar_transaccion(meses.db, meses.usuario.id, pago_id)
            for d in descontado.values():
                d.pop(pago_id, None)
            continue
        estaba_pagado = [c for c in meses.cuotas_reintegro(compra) if c.pagada]
        fila = meses.db.get(Transaccion, compra.id)
        en_pagado = bool(estaba_pagado) or (fila.reintegro_pago_id is not None and fila.reintegro_resumen == "pagado"
                                            and not meses.cuotas_reintegro(compra))
        otras = {c.id: (c.fecha_vencimiento, c.monto_proyectado, c.pagada) for c in meses.cuotas()
                 if c.transaccion.reintegro_de_id != compra.id}
        antes, saldo = meses.foto(), meses.saldo()
        monto = str(azar.choice([1000, 25000, 33333]))
        fecha = compra.fecha + timedelta(days=azar.randint(0, 90))
        if paso == "quitar":
            meses.quitar(compra)
        elif paso == "pendiente":
            meses.cargar(compra, monto, recibido=False)
        elif paso == "siguiente":
            meses.cargar(compra, monto, fecha=fecha, resumen="siguiente")
            pasadas[compra.id] += 1
        elif paso == "pagado":
            try:
                meses.cargar(compra, monto, fecha=fecha, resumen="pagado")
            except HTTPException:
                meses.db.rollback()
        elif paso == "cargar":
            meses.cargar(compra, monto, fecha=fecha)
        # Corregir un reintegro no toca la billetera, las otras compras ni sus reintegros.
        assert meses.saldo() == saldo
        assert otras == {c.id: (c.fecha_vencimiento, c.monto_proyectado, c.pagada) for c in meses.cuotas()
                         if c.transaccion.reintegro_de_id != compra.id}
        if en_pagado and paso in ("cargar", "quitar", "pendiente"):
            assert meses.foto() == antes  # si ya estaba descontado, no cambia lo que se debe
        if not elige:
            assert all(len(d) <= 1 for d in descontado.values())

    pago_todo = pagar(12)
    for compra in meses.compras:
        veces = descontado[compra.id]
        assert len(veces) <= 1 + pasadas[compra.id]
        if meses.cuotas_reintegro(compra) and meses.cuotas_reintegro(compra)[0].pagada:
            assert len(veces) >= 1
    if pago_todo:
        assert meses.sin_pagar() == 0
        esperado = COMPRA * 13 - sum((sum(d.values()) for d in descontado.values()), Decimal("0"))
        assert meses.pagado() == esperado
