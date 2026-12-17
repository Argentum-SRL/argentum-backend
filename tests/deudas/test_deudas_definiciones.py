"""
7.1 T0 — Naturaleza de los movimientos de deudas (definiciones_service).

Pedir prestado, devolver, prestar y cobrar mueven plata pero no son gasto ni ingreso; el costo
de una cuota y lo perdonado sí. Se controla en memoria (naturaleza, es_gasto, es_ingreso,
etiqueta) y en SQL (condicion_gasto, condicion_ingreso), con los mismos datos, y que la base
rechace un vínculo sin rol o un rol con el tipo cambiado.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models.deuda import SentidoDeuda, TipoDeuda, TipoMovimientoDeuda
from app.models.transaccion import OrigenTransaccion, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.services.definiciones_service import (
    Naturaleza,
    cargar_contexto,
    condicion_gasto,
    condicion_ingreso,
    es_gasto,
    es_ingreso,
    es_parte_de_deuda,
    etiqueta_movimiento,
    naturaleza,
)
from tests.deudas.ayuda_deudas import crear_cuenta, crear_deuda, crear_movimiento, crear_usuario

HOY = date(2026, 12, 16)
EGRESO = TipoTransaccion.EGRESO
INGRESO = TipoTransaccion.INGRESO


@pytest.mark.parametrize(
    "tipo,rol,esperada",
    [
        (INGRESO, "pedido", Naturaleza.PEDIDO_PRESTADO),
        (EGRESO, "devuelto", Naturaleza.DEVOLUCION_DEUDA),
        (EGRESO, "prestado", Naturaleza.PRESTADO),
        (INGRESO, "cobrado", Naturaleza.COBRO_DEUDA),
        (EGRESO, "costo", Naturaleza.EGRESO),
        (EGRESO, "perdon", Naturaleza.EGRESO),
        (INGRESO, "perdon", Naturaleza.INGRESO),
        (EGRESO, None, Naturaleza.EGRESO),
    ],
)
def test_d1_naturaleza_por_rol(tipo, rol, esperada):
    """D1: la parte de una deuda tiene su naturaleza; costo y perdón siguen siendo egreso o ingreso."""
    tx = Transaccion(tipo=tipo, rol_deuda=rol)
    assert naturaleza(tx) is esperada
    assert es_parte_de_deuda(tx) is (rol in ("pedido", "devuelto", "prestado", "cobrado"))


def _tx(db, usuario, cuenta, tipo, monto, rol=None, movimiento=None):
    tx = Transaccion(
        id=uuid4(), usuario_id=usuario.id, tipo=tipo, monto=Decimal(monto), moneda=Moneda.ARS,
        fecha=date(2026, 12, 10), descripcion="", billetera_id=cuenta.id,
        origen=OrigenTransaccion.MANUAL,
        movimiento_deuda_id=movimiento.id if movimiento is not None else None,
        rol_deuda=rol,
    )
    db.add(tx)
    db.flush()
    return tx


def _escenario(db):
    """Préstamo de banco (Debés) y préstamo a Juan (Te deben) con todas las filas posibles."""
    usuario = crear_usuario(db)
    cuenta = crear_cuenta(db, usuario)
    banco = crear_deuda(db, usuario, capital=Decimal("500000"), cantidad_cuotas=12)
    juan = crear_deuda(
        db, usuario, sentido=SentidoDeuda.TE_DEBEN, tipo=TipoDeuda.PERSONA, nombre="Juan",
        clave_persona="juan",
    )
    alta_banco = crear_movimiento(db, banco, TipoMovimientoDeuda.ALTA, "500000", date(2026, 12, 1))
    pago_banco = crear_movimiento(
        db, banco, TipoMovimientoDeuda.PAGO, "30000", date(2026, 12, 10), costo="35000",
        numero_cuota=1,
    )
    alta_juan = crear_movimiento(db, juan, TipoMovimientoDeuda.ALTA, "50000", date(2026, 12, 2))
    cobro_juan = crear_movimiento(db, juan, TipoMovimientoDeuda.PAGO, "20000", date(2026, 12, 10))
    perdon_juan = crear_movimiento(db, juan, TipoMovimientoDeuda.PERDON, "30000", date(2026, 12, 10))
    filas = {
        "pedido": _tx(db, usuario, cuenta, INGRESO, "500000", "pedido", alta_banco),
        "devuelto": _tx(db, usuario, cuenta, EGRESO, "30000", "devuelto", pago_banco),
        "costo": _tx(db, usuario, cuenta, EGRESO, "35000", "costo", pago_banco),
        "prestado": _tx(db, usuario, cuenta, EGRESO, "50000", "prestado", alta_juan),
        "cobrado": _tx(db, usuario, cuenta, INGRESO, "20000", "cobrado", cobro_juan),
        "perdon_cobrado": _tx(db, usuario, cuenta, INGRESO, "30000", "cobrado", perdon_juan),
        "perdon": _tx(db, usuario, cuenta, EGRESO, "30000", "perdon", perdon_juan),
        "gasto": _tx(db, usuario, cuenta, EGRESO, "1000"),
        "sueldo": _tx(db, usuario, cuenta, INGRESO, "2000"),
    }
    db.commit()
    return usuario, filas


def test_d2_gasto_e_ingreso_en_memoria_y_en_sql(sdb):
    """D2: solo el costo, lo perdonado y lo normal son gasto o ingreso; SQL y memoria coinciden."""
    usuario, filas = _escenario(sdb)
    ctx = cargar_contexto(sdb, usuario.id, hoy=HOY)
    gastos = {k for k, tx in filas.items() if es_gasto(tx, ctx)}
    ingresos = {k for k, tx in filas.items() if es_ingreso(tx, ctx)}
    assert gastos == {"costo", "perdon", "gasto"}
    assert ingresos == {"sueldo"}

    ids_gasto = set(sdb.execute(
        select(Transaccion.id).where(condicion_gasto(usuario.id, hoy=HOY))
    ).scalars())
    ids_ingreso = set(sdb.execute(
        select(Transaccion.id).where(condicion_ingreso(usuario.id, hoy=HOY))
    ).scalars())
    assert ids_gasto == {filas[k].id for k in gastos}
    assert ids_ingreso == {filas[k].id for k in ingresos}
    total_gasto = sdb.execute(
        select(func.sum(Transaccion.monto)).where(condicion_gasto(usuario.id, hoy=HOY))
    ).scalar_one()
    assert Decimal(total_gasto) == Decimal("66000.00")


def test_d3_etiquetas_del_historial(sdb):
    """D3: la parte de una deuda se ve con su etiqueta y no cuenta; el costo es un gasto."""
    usuario, filas = _escenario(sdb)
    ctx = cargar_contexto(sdb, usuario.id, hoy=HOY)
    assert etiqueta_movimiento(filas["pedido"], ctx) == (
        "Te prestaron", "nada", "No es ingreso: es plata prestada"
    )
    assert etiqueta_movimiento(filas["devuelto"], ctx) == (
        "Devolviste", "nada", "No es gasto: devolviste lo que debías"
    )
    assert etiqueta_movimiento(filas["prestado"], ctx) == (
        "Prestaste", "nada", "No es gasto: te la tienen que devolver"
    )
    assert etiqueta_movimiento(filas["cobrado"], ctx) == (
        "Te devolvieron", "nada", "No es ingreso: era plata tuya"
    )
    assert etiqueta_movimiento(filas["costo"], ctx) == ("Gasto", "gasto", None)
    assert etiqueta_movimiento(filas["perdon"], ctx) == ("Gasto", "gasto", None)


def test_d4_la_base_rechaza_vinculo_sin_rol_y_rol_con_tipo_cambiado(sdb):
    """D4: vínculo y rol van juntos; lo que entra es ingreso y lo que sale es egreso."""
    usuario = crear_usuario(sdb)
    cuenta = crear_cuenta(sdb, usuario)
    deuda = crear_deuda(sdb, usuario)
    alta = crear_movimiento(sdb, deuda, TipoMovimientoDeuda.ALTA, "1000", date(2026, 12, 1))
    sdb.commit()
    for tipo, rol, mov in (
        (INGRESO, None, alta),
        (INGRESO, "pedido", None),
        (EGRESO, "pedido", alta),
        (INGRESO, "devuelto", alta),
        (INGRESO, "costo", alta),
        (EGRESO, "otro", alta),
    ):
        with pytest.raises(IntegrityError):
            _tx(sdb, usuario, cuenta, tipo, "1000", rol, mov)
        sdb.rollback()
    assert _tx(sdb, usuario, cuenta, INGRESO, "1000", "pedido", alta).rol_deuda == "pedido"
