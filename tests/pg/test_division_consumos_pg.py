"""
7.14 D4 — PostgreSQL real: varias personas marcan lo suyo en el mismo ticket a la vez y no se pisan.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import threading

import pytest
from sqlalchemy import func, select

from app.core.division import ModoReparto
from app.models.division import (
    ConsumoItemDivision,
    EventoDivision,
    GastoDivision,
    ItemGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.services.division.acceso import grupo_para_cambiar
from app.services.division.consumos import marcar_lo_mio
from app.services.division.gastos import DatosGasto, crear_gasto
from app.services.division.reparto_gasto import ConsumoEntrada, PagadorEntrada
from tests.pg.conftest import fijar_hoy
from tests.pg.test_division_pg import _crear_dueno_y_grupo, _limpiar_usuario


@pytest.mark.parametrize("vuelta", range(4))
def test_pg_tres_personas_marcan_a_la_vez(SessionTesting, monkeypatch, vuelta):
    """Cada persona marca una cerveza de tres y la pizza al mismo tiempo: quedan las tres marcas."""
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        s = SessionTesting()
        try:
            grupo, yo = grupo_para_cambiar(s, uid, gid)
            gasto = crear_gasto(s, grupo, yo, DatosGasto(
                descripcion="Bar", total=Decimal("21000"), modo=ModoReparto.ITEMS,
                pagadores=(PagadorEntrada(pids["Ana"]),),
                consumos=(
                    ConsumoEntrada(Decimal("12000"), "Pizza"),
                    ConsumoEntrada(Decimal("9000"), "Cerveza", (), 3),
                ),
            ))
            gasto_id = gasto.id
            s.commit()
            items = list(s.scalars(
                select(ItemGastoDivision.id).where(ItemGastoDivision.gasto_id == gasto_id)
                .order_by(ItemGastoDivision.orden)
            ))
        finally:
            s.close()

        barrera = threading.Barrier(3)

        def _marcar(nombre: str) -> str:
            ses = SessionTesting()
            try:
                barrera.wait(timeout=5)
                g, _dueno = grupo_para_cambiar(ses, uid, gid)
                quien = ses.get(ParticipanteDivision, pids[nombre])
                marcar_lo_mio(ses, g, quien, gasto_id, [(items[0], None), (items[1], Decimal("1"))])
                ses.commit()
                return "ok"
            finally:
                ses.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            assert list(pool.map(_marcar, ("Ana", "Beto", "Caro"))) == ["ok"] * 3

        s = SessionTesting()
        try:
            marcas = s.execute(
                select(ConsumoItemDivision.item_id, func.count(), func.sum(ConsumoItemDivision.peso))
                .where(ConsumoItemDivision.item_id.in_(items))
                .group_by(ConsumoItemDivision.item_id)
            ).all()
            assert {i: (n, p) for i, n, p in marcas} == {i: (3, Decimal("3.00")) for i in items}
            partes = list(s.scalars(
                select(ParteGastoDivision.monto).where(ParteGastoDivision.gasto_id == gasto_id)
            ))
            assert partes == [Decimal("7000.00")] * 3
            assert s.get(GastoDivision, gasto_id).version == 4
            assert s.scalar(select(func.count()).select_from(EventoDivision).where(
                EventoDivision.grupo_id == gid, EventoDivision.tipo == "consumos_marcados"
            )) == 3
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)
