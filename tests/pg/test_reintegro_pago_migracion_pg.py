"""Reintegro en un resumen pagado (23/12/2026): migración f4a6c8e0b2d7 y borrados en PostgreSQL."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import importlib.util
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models.categoria import Categoria, TipoCategoria
from app.models.tarjeta_credito import RedTarjeta, TarjetaCredito
from app.models.transaccion import MetodoPago, OrigenTransaccion, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.services import transaccion_service, usuario_service
from tests.pg.conftest import crear_fixture_a
from tests.test_reintegro_resumen_pagado import DIC, NOV, Caso

COLUMNAS = {"reintegro_pago_id", "reintegro_resumen", "reintegro_vencimiento"}
INDICE = "ix_transacciones_reintegro_pago_id"
CHECK = "ck_transacciones_reintegro_resumen"


def _migracion():
    ruta = next((Path(__file__).resolve().parents[2] / "alembic" / "versions").glob("f4a6c8e0b2d7_*.py"))
    spec = importlib.util.spec_from_file_location("mig_f4a6c8e0b2d7", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _correr(pg_engine, funcion):
    with pg_engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            funcion()


def _estado(conn) -> tuple[set, bool, bool]:
    cols = {r[0] for r in conn.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='transacciones'"))}
    indice = conn.execute(text("SELECT count(*) FROM pg_indexes WHERE indexname=:n"), {"n": INDICE}).scalar()
    check = conn.execute(text("SELECT count(*) FROM pg_constraint WHERE conname=:n"), {"n": CHECK}).scalar()
    return cols & COLUMNAS, bool(indice), bool(check)


def _huella(conn) -> list:
    return conn.execute(text("SELECT id, monto, fecha, reintegro_esperado, billetera_id "
                             "FROM transacciones ORDER BY id")).fetchall()


def _fila(usuario_id, billetera_id, **kw) -> Transaccion:
    datos = dict(
        id=uuid4(), usuario_id=usuario_id, tipo=TipoTransaccion.EGRESO, monto=Decimal("100.00"),
        moneda=Moneda.ARS, fecha=date(2026, 11, 2), descripcion="Prueba",
        metodo_pago=MetodoPago.DEBITO, billetera_id=billetera_id, origen=OrigenTransaccion.MANUAL,
    )
    return Transaccion(**{**datos, **kw})


def test_mrp1_ida_y_vuelta_sin_tocar_filas(pg_engine, db, usuario_test):
    b = crear_fixture_a(db, usuario_test.id, date(2026, 11, 20))
    db.add(_fila(usuario_test.id, b.id, reintegro_esperado=Decimal("25.00")))
    db.commit()
    mig = _migracion()
    assert mig.down_revision == "c3e5a7b9d1f4"
    try:
        with pg_engine.connect() as conn:
            assert _estado(conn) == (COLUMNAS, True, True)
            antes = _huella(conn)
        _correr(pg_engine, mig.downgrade)
        with pg_engine.connect() as conn:
            assert _estado(conn) == (set(), False, False)
            assert _huella(conn) == antes
    finally:
        with pg_engine.connect() as conn:
            falta = not _estado(conn)[0]
        if falta:
            _correr(pg_engine, mig.upgrade)
    with pg_engine.connect() as conn:
        assert _estado(conn) == (COLUMNAS, True, True)
        assert _huella(conn) == antes
        llenas = conn.execute(text(
            "SELECT count(*) FROM transacciones "
            "WHERE reintegro_pago_id IS NOT NULL "
            "OR reintegro_resumen IS NOT NULL "
            "OR reintegro_vencimiento IS NOT NULL"
        ))
        assert llenas.scalar() == 0


def test_mrp2_solo_pagado_o_siguiente(db, usuario_test):
    b = crear_fixture_a(db, usuario_test.id, date(2026, 11, 20))
    db.add(_fila(usuario_test.id, b.id, reintegro_resumen="otro"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_mrp3_borrar_el_pago_suelta_a_la_compra(db, usuario_test):
    b = crear_fixture_a(db, usuario_test.id, date(2026, 11, 20))
    pago = _fila(usuario_test.id, b.id)
    db.add(pago)
    db.flush()
    compra = _fila(usuario_test.id, b.id, reintegro_pago_id=pago.id, reintegro_resumen="pagado")
    db.add(compra)
    db.commit()
    db.execute(text("DELETE FROM transacciones WHERE id=:i"), {"i": pago.id})
    db.commit()
    db.expire_all()
    assert db.get(Transaccion, compra.id).reintegro_pago_id is None


def test_mrp4_borrar_la_cuenta_de_la_persona(db, usuario_test):
    b = crear_fixture_a(db, usuario_test.id, date(2026, 11, 20))
    pago = _fila(usuario_test.id, b.id)
    db.add(pago)
    db.flush()
    db.add(_fila(usuario_test.id, b.id, reintegro_pago_id=pago.id, reintegro_resumen="siguiente"))
    db.commit()
    uid = usuario_test.id
    usuario_service.eliminar_usuario(db, usuario_test)
    assert db.execute(text("SELECT count(*) FROM transacciones WHERE usuario_id=:u"), {"u": uid}).scalar() == 0


def test_mrp5_el_caso_entero_en_postgres(db, usuario_test):
    """Con las claves de verdad: quitar, cargar, elegir, borrar el pago, pagar otra vez y borrar todo."""
    b = crear_fixture_a(db, usuario_test.id, date(2026, 11, 20))
    tarjeta = TarjetaCredito(
        id=uuid4(), usuario_id=usuario_test.id, nombre="Visa", limite_credito=Decimal("2000000"),
        dia_cierre=22, dia_vencimiento=4, billetera_id=b.id, red=RedTarjeta.VISA)
    if db.query(Categoria).filter(Categoria.nombre == "Banco").first() is None:
        db.add(Categoria(id=uuid4(), nombre="Banco", tipo=TipoCategoria.EGRESO))
    cat = Categoria(id=uuid4(), nombre=f"Súper {uuid4().hex[:6]}", tipo=TipoCategoria.EGRESO)
    db.add_all([tarjeta, cat])
    db.commit()
    caso = Caso(db, usuario_test, b, tarjeta, cat)
    compra = caso.comprar()
    caso.cargar(compra)
    pago = caso.pagar()
    assert pago.monto == Decimal("75000.00")
    for _ in range(3):
        caso.quitar(compra)
        caso.cargar(compra, "25000")
        assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago.id)
        caso.cargar(compra, "25000", resumen="siguiente")
        assert caso.donde(compra) == (DIC, Decimal("-25000.00"), False, None)
        caso.cargar(compra, "25000", resumen="pagado")
    caso.quitar(compra)
    transaccion_service.eliminar_transaccion(db, usuario_test.id, pago.id)
    caso.cargar(compra)
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), False, None)
    pago = caso.pagar()
    assert pago.monto == Decimal("75000.00")
    transaccion_service.eliminar_transaccion(db, usuario_test.id, compra.id)
    db.expire_all()
    assert [t.id for t in db.query(Transaccion).filter(Transaccion.usuario_id == usuario_test.id)] == [pago.id]
