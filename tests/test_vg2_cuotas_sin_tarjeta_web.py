"""
tests/test_vg2_cuotas_sin_tarjeta_web.py — VG2: lo que la web necesita de las cuotas sin tarjeta.

- GET /grupos-cuotas trae la cuenta de la que salen las cuotas (billetera_id), para editarla.
- Editar la cuenta de una compra sin tarjeta: las cuotas que faltan pasan a salir de la cuenta nueva
  con las mismas fechas y montos; las que ya salieron quedan donde estaban; no se mueve ningún saldo.
- Una compra sin tarjeta no se pasa a una tarjeta al editarla.
- Compra que ya venías pagando (cuota inicial 3 de 4) cargada el día que se creó la cuenta: las cuotas
  1 y 2, de antes del saldo de la cuenta, quedan pagadas sin tocar el saldo de hoy.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.models.billetera import TipoCuenta
from app.models.grupo_cuotas import GrupoCuotas
from app.models.usuario import Moneda
from app.routers import grupos_cuotas as router_grupos
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services import conciliacion_service, cuotas_service, cuotas_sin_tarjeta_service
from tests.test_ve_tasas import _usuario, sdb_fixture
from tests.test_vg_cuotas_sin_tarjeta import (
    HOY,
    _categoria,
    _compra,
    _cuenta,
    _cuotas,
    _fijar_hoy,
    _job,
    _tarjeta,
)

_ = sdb_fixture


def _grupo(db, padre) -> GrupoCuotas:
    grupo = db.get(GrupoCuotas, _cuotas(db, padre)[0].grupo_id)
    db.refresh(grupo)
    return grupo


def test_w1_resumen_trae_la_cuenta(sdb, monkeypatch):
    """W.1: sin tarjeta, el resumen trae billetera_id de la cuenta; con tarjeta, None."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    _compra(sdb, u, b, _categoria(sdb), HOY)
    r = router_grupos._obtener_resumenes_grupos(sdb, u.id)[0]
    assert r["billetera_id"] == b.id and r["sin_tarjeta"] is True


def test_w2_cambiar_la_cuenta_mueve_solo_lo_que_falta(sdb, monkeypatch):
    """W.2: después de la primera cuota, las 3 que faltan pasan a Ualá con las mismas fechas."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    uala = _cuenta(sdb, u, nombre="Ualá", saldo="300000")
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    _job(sdb, monkeypatch, date(2027, 1, 10))
    fechas = [c.fecha_vencimiento for c in _cuotas(sdb, padre)]
    cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(billetera_id=uala.id))
    cuotas = _cuotas(sdb, padre)
    assert [c.fecha_vencimiento for c in cuotas] == fechas
    assert [c.monto_proyectado for c in cuotas] == [Decimal("40000.00")] * 4
    assert [c.transaccion.billetera_id for c in cuotas] == [mp.id, uala.id, uala.id, uala.id]
    sdb.refresh(padre)
    assert padre.billetera_id == uala.id
    sdb.refresh(mp)
    sdb.refresh(uala)
    assert mp.saldo_actual == Decimal("460000.00") and uala.saldo_actual == Decimal("300000.00")
    assert _job(sdb, monkeypatch, date(2027, 2, 10)) == 1
    sdb.refresh(uala)
    assert uala.saldo_actual == Decimal("260000.00")
    for cuenta in (mp, uala):
        sdb.refresh(cuenta)
        teorico = conciliacion_service.calcular_saldo_teorico(sdb, cuenta.id, date(2027, 2, 10))
        assert teorico == cuenta.saldo_actual


def test_w3_cuenta_de_inversion_o_compra_pagada(sdb, monkeypatch):
    """W.3: a una cuenta de inversión no (400); con todas las cuotas pagadas tampoco (400)."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    inv = _cuenta(sdb, u, nombre="Balance", es_inversion=True, tipo_cuenta=TipoCuenta.INVERSION)
    otra = _cuenta(sdb, u, nombre="Ualá")
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY, cant=1, total="50000")
    with pytest.raises(HTTPException) as e1:
        cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(billetera_id=inv.id))
    assert e1.value.status_code == 400
    assert e1.value.detail == cuotas_sin_tarjeta_service.TEXTO_CUENTA_INVERSION
    sdb.rollback()
    _job(sdb, monkeypatch, date(2027, 1, 10))
    with pytest.raises(HTTPException) as e2:
        cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(billetera_id=otra.id))
    assert e2.value.status_code == 400 and e2.value.detail == cuotas_sin_tarjeta_service.TEXTO_YA_PAGADA


def test_w4_cuenta_en_otra_moneda(sdb, monkeypatch):
    """W.4: las cuotas en pesos no pasan a una cuenta en dólares (400)."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    usd = _cuenta(sdb, u, nombre="Dólares")
    usd.moneda = Moneda.USD
    sdb.commit()
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    with pytest.raises(HTTPException) as e:
        cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(billetera_id=usd.id))
    assert e.value.status_code == 400


def test_w5_no_se_pasa_a_tarjeta(sdb, monkeypatch):
    """W.5: una compra sin tarjeta no se edita a una tarjeta (400 con su texto)."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    t = _tarjeta(sdb, u, _cuenta(sdb, u, nombre="Galicia"))
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    with pytest.raises(HTTPException) as e:
        cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(tarjeta_id=t.id))
    assert e.value.status_code == 400 and e.value.detail == cuotas_sin_tarjeta_service.TEXTO_NO_USA_TARJETA


def test_w6_descripcion_y_monto_siguen_igual(sdb, monkeypatch):
    """W.6: cambiar descripción y monto total recalcula solo las cuotas que faltan, sin mover saldo."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    _job(sdb, monkeypatch, date(2027, 1, 10))
    cuotas_service.actualizar_grupo(
        sdb, _grupo(sdb, padre),
        GrupoCuotasUpdate(descripcion="Zapas", monto_total_nuevo=Decimal("190000")),
    )
    cuotas = _cuotas(sdb, padre)
    assert [c.monto_proyectado for c in cuotas[1:]] == [Decimal("50000.00")] * 3
    assert cuotas[1].transaccion.descripcion == "Zapas (Cuota 2/4)"
    sdb.refresh(mp)
    assert mp.saldo_actual == Decimal("460000.00")


def test_w7_compra_que_ya_venias_pagando(sdb, monkeypatch):
    """W.7: 4 cuotas, la próxima es la 3 el 05/01: la 1 y la 2 quedan pagadas sin tocar el saldo de hoy."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    mp.fecha_creacion = mp.fecha_creacion.replace(year=2026, month=12, day=10)
    sdb.commit()
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY, primer_v=date(2027, 1, 5), cuota_inicial=3)
    cuotas = _cuotas(sdb, padre)
    assert [c.numero_cuota for c in cuotas] == [1, 2, 3, 4]
    assert [c.pagada for c in cuotas] == [True, True, False, False]
    assert [c.fecha_vencimiento for c in cuotas[:3]] == [date(2026, 11, 5), date(2026, 12, 7), date(2027, 1, 5)]
    sdb.refresh(mp)
    assert mp.saldo_actual == Decimal("500000.00")
    assert conciliacion_service.calcular_saldo_teorico(sdb, mp.id, HOY) == mp.saldo_actual
    r = router_grupos._obtener_resumenes_grupos(sdb, u.id)[0]
    assert r["cantidad_pagadas"] == 2 and r["proximo_vencimiento"] == date(2027, 1, 5)
