# -*- coding: utf-8 -*-
"""
Pruebas unitarias de naturaleza, es_espejo y es_devolucion_parte (TE.6, TE.6b, TE.6c).
Sin base de datos: filas armadas en memoria con Transaccion y TransferenciaInterna.
"""
from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest

from app.models.transaccion import TipoTransaccion, Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.services.definiciones_service import (
    Naturaleza,
    es_devolucion_parte,
    es_espejo,
    naturaleza,
)


def _casos_te6() -> list[tuple[str, object, Naturaleza]]:
    """Devuelve los 16 casos canónicos (a)-(p) de TE.6."""
    return [
        ("a", Transaccion(tipo=TipoTransaccion.EGRESO), Naturaleza.EGRESO),
        ("b", Transaccion(tipo=TipoTransaccion.INGRESO), Naturaleza.INGRESO),
        (
            "c",
            Transaccion(tipo=TipoTransaccion.EGRESO, es_padre_cuotas=True),
            Naturaleza.PADRE_CUOTAS,
        ),
        (
            "d",
            Transaccion(tipo=TipoTransaccion.EGRESO, es_cuota_hija=True),
            Naturaleza.CUOTA_HIJA,
        ),
        (
            "e",
            Transaccion(
                tipo=TipoTransaccion.EGRESO,
                pago_resumen_vencimiento=date(2026, 11, 4),
            ),
            Naturaleza.PAGO_RESUMEN,
        ),
        (
            "f",
            Transaccion(tipo=TipoTransaccion.EGRESO, pago_origen_id=uuid4()),
            Naturaleza.CARGO_DE_PAGO,
        ),
        (
            "g",
            Transaccion(tipo=TipoTransaccion.EGRESO, movimiento_meta_id=uuid4()),
            Naturaleza.APORTE_META,
        ),
        (
            "h",
            Transaccion(tipo=TipoTransaccion.INGRESO, movimiento_meta_id=uuid4()),
            Naturaleza.RETIRO_META,
        ),
        (
            "i",
            Transaccion(tipo=TipoTransaccion.EGRESO, suscripcion_id=uuid4()),
            Naturaleza.COBRO_SUSCRIPCION,
        ),
        (
            "j",
            Transaccion(
                tipo=TipoTransaccion.EGRESO,
                reintegro_de_id=uuid4(),
                tipo_espejo="reintegro",
            ),
            Naturaleza.REINTEGRO,
        ),
        (
            "k",
            Transaccion(
                tipo=TipoTransaccion.EGRESO,
                reintegro_de_id=uuid4(),
                tipo_espejo=None,
            ),
            Naturaleza.REINTEGRO,
        ),
        (
            "l",
            Transaccion(
                tipo=TipoTransaccion.EGRESO,
                reintegro_de_id=uuid4(),
                tipo_espejo="parte",
            ),
            Naturaleza.DEVOLUCION_PARTE,
        ),
        (
            "m",
            Transaccion(
                tipo=TipoTransaccion.EGRESO,
                es_cuota_hija=True,
                reintegro_de_id=uuid4(),
            ),
            Naturaleza.CUOTA_HIJA,
        ),
        (
            "n",
            Transaccion(
                tipo=TipoTransaccion.EGRESO,
                es_cuota_hija=True,
                suscripcion_id=uuid4(),
            ),
            Naturaleza.CUOTA_HIJA,
        ),
        ("o", TransferenciaInterna(), Naturaleza.TRANSFERENCIA),
        (
            "p",
            Transaccion(
                tipo=TipoTransaccion.EGRESO,
                es_padre_cuotas=True,
                pago_resumen_vencimiento=date(2026, 11, 4),
            ),
            Naturaleza.PADRE_CUOTAS,
        ),
    ]


@pytest.mark.parametrize(
    "caso,tx,esperado",
    _casos_te6(),
    ids=[c[0] for c in _casos_te6()],
)
def test_te6_naturaleza(caso: str, tx: object, esperado: Naturaleza) -> None:
    """TE.6: naturaleza(tx) respeta los 16 casos y el orden exacto de prioridad."""
    assert naturaleza(tx) is esperado


def test_te6b_rasgos_espejo_y_devolucion_parte() -> None:
    """TE.6b: rasgos independientes es_espejo y es_devolucion_parte."""
    tx_a = Transaccion(tipo=TipoTransaccion.EGRESO)
    tx_j = Transaccion(
        tipo=TipoTransaccion.EGRESO,
        reintegro_de_id=uuid4(),
        tipo_espejo="reintegro",
    )
    tx_k = Transaccion(
        tipo=TipoTransaccion.EGRESO,
        reintegro_de_id=uuid4(),
        tipo_espejo=None,
    )
    tx_l = Transaccion(
        tipo=TipoTransaccion.EGRESO,
        reintegro_de_id=uuid4(),
        tipo_espejo="parte",
    )
    tx_m = Transaccion(
        tipo=TipoTransaccion.EGRESO,
        es_cuota_hija=True,
        reintegro_de_id=uuid4(),
    )
    tx_m_parte = Transaccion(
        tipo=TipoTransaccion.EGRESO,
        es_cuota_hija=True,
        reintegro_de_id=uuid4(),
        tipo_espejo="parte",
    )

    assert es_espejo(tx_a) is False
    assert es_espejo(tx_j) is True
    assert es_espejo(tx_m) is True

    assert es_devolucion_parte(tx_l) is True
    assert es_devolucion_parte(tx_j) is False
    assert es_devolucion_parte(tx_k) is False
    assert es_devolucion_parte(tx_m_parte) is True


# Combinaciones reales medidas en la base local el 28/11/2026 (tarea A):
# (tipo, padre, hija, pago_resumen, pago_origen, meta, reintegro_de, tipo_espejo, susc)
COMBOS_REALES = [
    ("egreso", False, False, False, False, False, False, None, False),  # 1980 filas
    ("egreso", False, True, False, False, False, False, None, False),  # 374 filas
    ("egreso", True, False, False, False, False, False, None, False),  # 214 filas
    ("ingreso", False, False, False, False, False, False, None, False),  # 92 filas
    ("egreso", False, True, False, False, False, False, None, True),  # 59 filas
    ("egreso", True, False, False, False, False, False, None, True),  # 59 filas
    ("egreso", False, False, False, False, True, False, None, False),  # 49 filas
    ("egreso", False, False, True, False, False, False, None, False),  # 33 filas
    ("egreso", False, False, False, False, False, False, None, True),  # 21 filas
    ("egreso", False, True, False, False, False, True, "reintegro", False),  # 12 filas
    ("egreso", True, False, False, False, False, True, "reintegro", False),  # 12 filas
    ("egreso", False, False, False, False, False, True, "reintegro", False),  # 10 filas
    ("egreso", False, False, False, False, False, True, "parte", False),  # 6 filas
]


def test_te6c_equivalencias_en_combos_reales() -> None:
    """TE.6c: las equivalencias de J-1 valen en las 13 combinaciones reales medidas."""
    for (
        tipo_str,
        padre,
        hija,
        pago_resumen,
        pago_origen,
        meta,
        reintegro_de,
        tipo_esp,
        susc,
    ) in COMBOS_REALES:
        tx = Transaccion(
            tipo=(
                TipoTransaccion.INGRESO
                if tipo_str == "ingreso"
                else TipoTransaccion.EGRESO
            ),
            es_padre_cuotas=padre,
            es_cuota_hija=hija,
            pago_resumen_vencimiento=date(2026, 11, 4) if pago_resumen else None,
            pago_origen_id=uuid4() if pago_origen else None,
            movimiento_meta_id=uuid4() if meta else None,
            reintegro_de_id=uuid4() if reintegro_de else None,
            tipo_espejo=tipo_esp,
            suscripcion_id=uuid4() if susc else None,
        )
        nat = naturaleza(tx)
        assert (nat is Naturaleza.PADRE_CUOTAS) is padre
        assert (nat is Naturaleza.CUOTA_HIJA) is hija
        assert es_espejo(tx) is reintegro_de
        assert es_devolucion_parte(tx) is (tipo_esp == "parte")
        assert (nat is Naturaleza.PAGO_RESUMEN) is pago_resumen
        assert (nat is Naturaleza.CARGO_DE_PAGO) is pago_origen
        assert (nat in (Naturaleza.APORTE_META, Naturaleza.RETIRO_META)) is meta
