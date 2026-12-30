"""
Reintegro con tarjeta cuando se borra o se edita un pago y los pagos siguientes se vuelven a aplicar.

La deuda es siempre compras menos reintegros menos pagos, aunque después se quite y se vuelva a cargar el reintegro.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import random

import pytest
from sqlalchemy import select

from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.transaccion import Transaccion
from app.schemas.transaccion import TransaccionUpdate
from app.services import transaccion_service
from tests.test_pagos_resumen_borrar import _indice_como_en_postgres
from tests.test_reintegro_resumen_meses import COMPRA, FECHAS_TARJETA, REINTEGRO, Meses, meses_fixture
from tests.test_reintegro_resumen_pagado import (
    billetera_ars_fixture, caso_fixture, categoria_fixture, db_fixture, setup_sqlite_compat, tarjeta_fixture,
    usuario_fixture,
)

_ = (
    _indice_como_en_postgres, meses_fixture, billetera_ars_fixture, caso_fixture, categoria_fixture, db_fixture,
    setup_sqlite_compat, tarjeta_fixture, usuario_fixture,
)  # fixtures compartidas


def saldos(m: Meses) -> list[SaldoArrastradoTarjeta]:
    return list(m.db.scalars(
        select(SaldoArrastradoTarjeta).where(SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO)
    ).all())


def controlar(m: Meses, reintegros: int, detalle=None) -> None:
    deuda = m.sin_pagar() + sum((s.monto_restante for s in saldos(m)), D(0))
    assert deuda == COMPRA * 13 - REINTEGRO * reintegros - m.pagado(), detalle


def diferencias(m: Meses) -> D:
    """Lo pagado de más, que va en movimientos aparte."""
    return sum((t.monto for t in m.db.scalars(
        select(Transaccion).where(Transaccion.pago_origen_id.is_not(None))).all()), D(0))


def cargar(m: Meses, i: int) -> None:
    m.cargar(m.compras[i], fecha=m.resumenes[i][0] - timedelta(days=2))


@pytest.mark.parametrize("montos", [("40000", "40000"), ("40000", "135000"), ("40000", "100000"), ("10000", "165000")])
@pytest.mark.parametrize("antes", ["cargado", "recargado", "quitado"])
def test_borrar_el_pago_anterior(meses: Meses, antes, montos):
    meses.preparar(22, 4)
    cargar(meses, 1)
    primero = meses.pagar_mes(0, monto=D(montos[0]))
    meses.pagar_mes(1, monto=D(montos[1]))
    controlar(meses, 1)
    if antes != "cargado":
        meses.quitar(meses.compras[1])
    if antes == "recargado":
        cargar(meses, 1)
        controlar(meses, 1)
    transaccion_service.eliminar_transaccion(meses.db, meses.usuario.id, primero.id)
    controlar(meses, 0 if antes == "quitado" else 1)
    if antes != "quitado":
        meses.quitar(meses.compras[1])
    cargar(meses, 1)
    controlar(meses, 1)


@pytest.mark.parametrize("cual,nuevo", [(0, "20000"), (0, "60000"), (1, "30000"), (1, "70000")])
@pytest.mark.parametrize("antes", ["cargado", "recargado", "quitado"])
def test_editar_un_pago_con_reintegro(meses: Meses, antes, cual, nuevo):
    """El resumen 1 tiene un reintegro. Se cambia el monto de ese pago o del anterior."""
    meses.preparar(22, 4)
    cargar(meses, 1)
    pagos = [meses.pagar_mes(0, monto=D("40000")), meses.pagar_mes(1, monto=D("50000"))]
    if antes != "cargado":
        meses.quitar(meses.compras[1])
    if antes == "recargado":
        cargar(meses, 1)
    transaccion_service.actualizar_transaccion(
        meses.db, meses.usuario.id, pagos[cual].id, TransaccionUpdate(monto=D(nuevo)))
    controlar(meses, 0 if antes == "quitado" else 1)
    if antes != "quitado":
        meses.quitar(meses.compras[1])
    cargar(meses, 1)
    controlar(meses, 1)


@pytest.mark.parametrize("nuevo", ["50000", "74000"])
@pytest.mark.parametrize("recargar", [False, True])
def test_editar_el_pago_que_desconto_el_reintegro(meses: Meses, recargar, nuevo):
    """Pagó 75.000 (100.000 menos el reintegro) y lo corrige: falta la diferencia, con el reintegro contado una vez."""
    meses.preparar(22, 4)
    cargar(meses, 0)
    pago = meses.pagar_mes(0)
    assert pago.monto == COMPRA - REINTEGRO
    if recargar:
        meses.quitar(meses.compras[0])
        cargar(meses, 0)
    transaccion_service.actualizar_transaccion(
        meses.db, meses.usuario.id, pago.id, TransaccionUpdate(monto=D(nuevo)))
    controlar(meses, 1)
    assert sum((s.monto_restante for s in saldos(meses)), D(0)) == D("75000") - D(nuevo)
    transaccion_service.actualizar_transaccion(
        meses.db, meses.usuario.id, pago.id, TransaccionUpdate(monto=D("75000.01")))
    assert (pago.monto, diferencias(meses)) == (D("75000"), D("0.01"))


@pytest.mark.parametrize("semilla", range(40))
def test_en_cualquier_orden(meses: Meses, semilla):
    azar = random.Random(semilla)
    meses.preparar(*azar.choice(FECHAS_TARJETA))
    con_reintegro, pagos, hecho = set(), [], []
    for _paso in range(18):
        accion, i = azar.choice("RQQPPPPB"), azar.randrange(4)
        if accion == "R" and i not in con_reintegro:
            cargar(meses, i)
            con_reintegro.add(i)
        elif accion == "Q" and i in con_reintegro:
            meses.quitar(meses.compras[i])
            if pagos and azar.random() < 0.4:
                transaccion_service.eliminar_transaccion(
                    meses.db, meses.usuario.id, pagos.pop(azar.randrange(len(pagos))))
                accion = "QB"
            cargar(meses, i)
        elif accion == "P":
            venc = meses.resumenes[i][1]
            debe = sum((c.monto_proyectado for c in meses.cuotas() if not c.pagada and c.fecha_vencimiento <= venc), D(0))
            debe += sum((s.monto_restante for s in saldos(meses)), D(0))
            if debe <= 0 or any(s.fecha_vencimiento_resumen > venc for s in saldos(meses)):
                continue
            monto = (debe * azar.choice([10, 40, 70, 100]) / 100).quantize(D("0.01"))
            pagos.append(meses.pagar(venc, venc - timedelta(days=1), monto=monto).id)
        elif accion == "B" and pagos:
            transaccion_service.eliminar_transaccion(
                meses.db, meses.usuario.id, pagos.pop(azar.randrange(len(pagos))))
        else:
            continue
        hecho.append((accion, i))
        controlar(meses, len(con_reintegro), hecho)


@pytest.mark.parametrize("semilla", [*range(20), 1004, 2000])
def test_editar_en_cualquier_orden(meses: Meses, semilla):
    """Se editan pagos hacia arriba y hacia abajo. Lo que no entra queda como diferencia."""
    azar = random.Random(semilla)
    meses.preparar(*azar.choice(FECHAS_TARJETA))
    con_reintegro, pagos, hecho = set(), [], []

    for _paso in range(18):
        accion, i = azar.choice("RQPPPEEEEB"), azar.randrange(4)
        if accion == "R" and i not in con_reintegro:
            cargar(meses, i)
            con_reintegro.add(i)
        elif accion == "Q" and i in con_reintegro:
            meses.quitar(meses.compras[i])
            cargar(meses, i)
        elif accion == "P":
            venc = meses.resumenes[i][1]
            debe = sum((c.monto_proyectado for c in meses.cuotas() if not c.pagada and c.fecha_vencimiento <= venc), D(0))
            debe += sum((s.monto_restante for s in saldos(meses)), D(0))
            if debe <= 0 or any(s.fecha_vencimiento_resumen > venc for s in saldos(meses)):
                continue
            monto = (debe * azar.choice([10, 40, 70, 100]) / 100).quantize(D("0.01"))
            pagos.append(meses.pagar(venc, venc - timedelta(days=1), monto=monto).id)
        elif accion == "E" and pagos:
            pago = meses.db.get(Transaccion, azar.choice(pagos))
            viejo, nuevo = pago.monto, (pago.monto * azar.choice([20, 60, 90, 110, 150, 400]) / 100).quantize(D("0.01"))
            de_mas, i = diferencias(meses), (viejo, nuevo)
            transaccion_service.actualizar_transaccion(
                meses.db, meses.usuario.id, pago.id, TransaccionUpdate(monto=nuevo))
            assert pago.monto + diferencias(meses) == nuevo + de_mas
            assert pago.monto == nuevo or viejo <= pago.monto < nuevo
        elif accion == "B" and pagos:
            transaccion_service.eliminar_transaccion(
                meses.db, meses.usuario.id, pagos.pop(azar.randrange(len(pagos))))
        else:
            continue
        hecho.append((accion, i))
        controlar(meses, len(con_reintegro), hecho)
