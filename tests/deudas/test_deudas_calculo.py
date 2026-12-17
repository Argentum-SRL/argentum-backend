"""
7.1 T0 — Cuentas puras de las deudas (app/services/deudas/calculo.py y nombres.py).

Números de referencia fijos, calculados a mano con el sistema francés:
$ 1.000.000 en 12 cuotas, TNA 66% → tasa mensual 5,5%; cuota pura $ 116.029,23;
cuota 1 = devolución $ 61.029,23 + interés $ 55.000 + IVA 21% $ 11.550 = $ 127.579,23.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.services.deudas.calculo import (
    CuotaPlan,
    cuota_estimada,
    fecha_de_cuota,
    plan_adelanto,
    plan_prestamo,
    separar_pago,
    situacion_central_deudores,
    tna_desde_cuota,
)
from app.services.deudas.nombres import clave_de_persona
from app.utils.cuotas import calcular_plan_cuotas
from app.utils.tasas import tna_a_mensual

D = Decimal


def test_c1_plan_frances_con_iva_primera_y_ultima_cuota():
    """C1: la primera cuota separa devolución, interés e IVA; la última cierra el saldo."""
    plan = plan_prestamo(1000000, 12, 66, date(2027, 1, 31))
    assert len(plan) == 12
    assert plan[0] == CuotaPlan(
        numero=1, fecha_vencimiento=date(2027, 1, 31), capital=D("61029.23"),
        interes=D("55000.00"), iva=D("11550.00"), total=D("127579.23"),
    )
    assert plan[0].costo == D("66550.00")
    assert plan[1].total == D("126874.34")
    assert plan[11].capital == D("109980.33")
    assert plan[11].total == D("117299.52")
    assert sum(c.capital for c in plan) == D("1000000.00")
    assert sum(c.total for c in plan) == D("1474744.44")


def test_c2_plan_usa_la_cuota_unica_de_la_app():
    """C2: devolución + interés de cada cuota (menos la última) es la cuota pura de la app."""
    pura = calcular_plan_cuotas(D("1000000"), 12, tna_a_mensual(D("66")))["monto_cuota"]
    plan = plan_prestamo(1000000, 12, 66)
    assert all(c.capital + c.interes == pura for c in plan[:-1])
    assert all(c.iva == (c.interes * D("0.21")).quantize(D("0.01")) for c in plan)
    assert [c.total for c in plan] == sorted((c.total for c in plan), reverse=True)


def test_c3_sin_tasa_todo_es_devolucion():
    """C3: sin tasa o con tasa 0 no hay costo."""
    for tna in (None, 0):
        plan = plan_prestamo(120000, 3, tna)
        assert [c.total for c in plan] == [D("40000.00")] * 3
        assert all(c.costo == D("0.00") for c in plan)
    assert plan_prestamo(0, 3, 50) == []
    assert plan_prestamo(1000, 0, 50) == []


def test_c4_cuota_estimada_es_la_primera():
    """C4: la cuota estimada es la primera cuota del plan (la más alta)."""
    assert cuota_estimada(1000000, 12, 66) == D("127579.23")
    assert cuota_estimada(0, 12, 66) is None


def test_c5_tasa_deducida_de_la_cuota_real():
    """C5: con la cuota real se deduce la tasa; ida y vuelta da la misma TNA."""
    assert tna_desde_cuota(1000000, 12, D("127579.23")) == D("66.0000")
    # Un solo pago: 1.100.000 por 1.000.000 → interés + IVA = 10% → TNA 0,1 / 1,21 × 1200
    assert tna_desde_cuota(1000000, 1, 1100000) == D("99.1736")
    # Cuota que no pasa de lo recibido: préstamo sin costo
    assert tna_desde_cuota(120000, 3, 40000) == D("0")
    assert tna_desde_cuota(120000, 3, 39000) == D("0")
    # Dato imposible: la app sigue con la estimada
    assert tna_desde_cuota(1000, 2, 1000000000) is None
    assert tna_desde_cuota(0, 2, 100) is None


def test_c6_adelanto_un_pago_con_interes_simple():
    """C6: adelanto de 300.000 por 28 días a TNA 66% → interés 15.189,04 + IVA 3.189,70."""
    plan = plan_adelanto(300000, 66, date(2026, 12, 5), date(2027, 1, 2))
    assert plan == [
        CuotaPlan(
            numero=1, fecha_vencimiento=date(2027, 1, 2), capital=D("300000.00"),
            interes=D("15189.04"), iva=D("3189.70"), total=D("318378.74"),
        )
    ]
    # Cobro el mismo día: se cuenta 1 día
    assert plan_adelanto(365000, 100, date(2026, 12, 5), date(2026, 12, 5))[0].interes == D("1000.00")


def test_c7_separar_pago_real():
    """C7: la devolución es la del plan; lo que sobra es costo; si pagó menos, todo es devolución."""
    cuota = plan_prestamo(1000000, 12, 66)[0]
    assert separar_pago(D("127579.23"), cuota) == (D("61029.23"), D("66550.00"))
    assert separar_pago(D("130000"), cuota) == (D("61029.23"), D("68970.77"))
    assert separar_pago(D("50000"), cuota) == (D("50000.00"), D("0.00"))
    assert separar_pago(D("0"), cuota) == (D("0.00"), D("0.00"))


@pytest.mark.parametrize(
    "dias,situacion",
    [(0, 1), (31, 1), (32, 2), (90, 2), (91, 3), (180, 3), (181, 4), (365, 4), (366, 5)],
)
def test_c8_situacion_central_de_deudores(dias, situacion):
    """C8: situación del BCRA por días de atraso."""
    assert situacion_central_deudores(dias) == situacion


def test_c9_fechas_de_cuotas_y_clave_de_persona():
    """C9: cuotas el mismo día de cada mes (o el último) y una sola clave por persona."""
    assert fecha_de_cuota(date(2027, 1, 31), 2) == date(2027, 2, 28)
    assert fecha_de_cuota(date(2027, 1, 31), 3) == date(2027, 3, 31)
    assert fecha_de_cuota(None, 3) is None
    assert clave_de_persona("  JUÁN   Pérez ") == "juan perez"
    assert clave_de_persona("juan perez") == clave_de_persona("Juan Pérez")
