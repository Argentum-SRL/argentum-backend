# -*- coding: utf-8 -*-
"""
tests/analisis_d_helpers.py
Helpers reutilizables para los tests de fase_d_agregados_analisis (SQLite).
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID, uuid4

import sqlalchemy.types as types
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.subcategoria import Subcategoria
from app.models.tools import IPCCache
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)

HOY_PD1 = date(2026, 11, 20)


def activar_sqlite_compat(monkeypatch) -> bool:
    """Configura compatibilidad de JSONB y UUID para SQLite en memoria."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_processor = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        proc = orig_uuid_processor(self, dialect)
        if proc is None:
            return None

        def process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except ValueError:
                    pass
            return proc(value)

        return process

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    return had_sqlite


def desactivar_sqlite_compat(had_sqlite: bool) -> None:
    """Restaura el dispatcher de JSONB si fue modificado."""
    if not had_sqlite:
        dispatcher = getattr(JSONB, "_compiler_dispatcher", None)
        if dispatcher is not None and hasattr(dispatcher, "specs"):
            dispatcher.specs.pop("sqlite", None)


def crear_sesion_sqlite() -> Session:
    """Crea una base SQLite en memoria con todas las tablas de app.models."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models
    Base.metadata.create_all(bind=engine)
    testing_session = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=engine,
    )
    return testing_session()


def crear_usuario(
    db: Session,
    ciclo_tipo: CicloTipo = CicloTipo.DIA_FIJO,
    ciclo_param: str = "1",
    moneda: Moneda = Moneda.ARS,
) -> Usuario:
    u = Usuario(
        id=uuid4(),
        email=f"pd1_{uuid4().hex[:8]}@example.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=moneda,
        ciclo_tipo=ciclo_tipo,
        ciclo_valor=ciclo_param,
        ciclo_ajuste_direccion=None,
        nombre="Persona",
        apellido="PD1",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def crear_billetera(
    db: Session,
    usuario_id: UUID,
    nombre: str = "Galicia",
    moneda: Moneda = Moneda.ARS,
) -> Billetera:
    b = Billetera(
        id=uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=moneda,
        saldo_actual=Decimal("1000000"),
        saldo_inicial=Decimal("0"),
        es_principal=True,
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def crear_tx(
    db: Session,
    usuario_id: UUID,
    billetera_id: UUID,
    tipo: TipoTransaccion,
    monto: Decimal,
    fecha: date,
    moneda: Moneda = Moneda.ARS,
    categoria_id: Optional[UUID] = None,
    subcategoria_id: Optional[UUID] = None,
    descripcion: Optional[str] = "",
    metodo_pago: MetodoPago = MetodoPago.DEBITO,
) -> Transaccion:
    tx = Transaccion(
        id=uuid4(),
        usuario_id=usuario_id,
        billetera_id=billetera_id,
        categoria_id=categoria_id,
        subcategoria_id=subcategoria_id,
        tipo=tipo,
        monto=monto,
        moneda=moneda,
        fecha=fecha,
        descripcion=descripcion,
        metodo_pago=metodo_pago,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        es_padre_cuotas=False,
        es_cuota_hija=False,
    )
    db.add(tx)
    return tx


def cargar_ipc(db: Session, serie: list[tuple[str, str]]) -> None:
    """Inserta filas exactas en ipc_cache."""
    for mes, indice in serie:
        db.add(
            IPCCache(
                id=uuid4(),
                fecha_dato=mes,
                indice_acumulado=Decimal(indice),
                fuente="INDEC",
                es_estimado=False,
            )
        )
    db.commit()


def cargar_pd1(
    db: Session,
    con_ipc: bool = True,
) -> tuple[Usuario, Billetera, Categoria, Subcategoria]:
    """Crea la persona PD1 del prompt fase_d_agregados_analisis."""
    user = crear_usuario(db, CicloTipo.DIA_FIJO, "1", Moneda.ARS)
    galicia = crear_billetera(db, user.id, "Galicia", Moneda.ARS)

    cat_ing = Categoria(
        id=uuid4(),
        nombre="Sueldo",
        tipo=TipoCategoria.INGRESO,
    )
    cat_gasto = Categoria(
        id=uuid4(),
        nombre="Compras",
        tipo=TipoCategoria.EGRESO,
    )
    db.add_all([cat_ing, cat_gasto])
    db.flush()

    sub_comun = Subcategoria(
        id=uuid4(),
        categoria_id=cat_gasto.id,
        nombre="Supermercado",
    )
    db.add(sub_comun)
    db.flush()

    if con_ipc:
        cargar_ipc(
            db,
            [
                ("2025-11", "100"),
                ("2026-08", "120"),
                ("2026-09", "125"),
                ("2026-10", "130"),
            ],
        )

    for fecha_ing in (date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)):
        crear_tx(
            db,
            user.id,
            galicia.id,
            TipoTransaccion.INGRESO,
            Decimal("1000000"),
            fecha_ing,
            categoria_id=cat_ing.id,
            descripcion="Sueldo",
        )

    gastos = [
        (date(2025, 11, 5), "Coto", Decimal("250000")),
        (date(2025, 11, 25), "Coto", Decimal("100000")),
        (date(2026, 9, 5), "Día", Decimal("500000")),
        (date(2026, 10, 5), "Dia", Decimal("520000")),
        (date(2026, 10, 10), "Heladera (Cuota 1/6)", Decimal("50000")),
        (date(2026, 10, 25), "Farmacia", Decimal("100000")),
        (date(2026, 11, 5), "Día", Decimal("150000")),
        (date(2026, 11, 10), "Heladera (Cuota 2/6)", Decimal("50000")),
        (date(2026, 11, 15), "farmacia", Decimal("60000")),
    ]
    for f_tx, desc, monto in gastos:
        crear_tx(
            db,
            user.id,
            galicia.id,
            TipoTransaccion.EGRESO,
            monto,
            f_tx,
            categoria_id=cat_gasto.id,
            subcategoria_id=sub_comun.id,
            descripcion=desc,
        )

    db.commit()
    return user, galicia, cat_gasto, sub_comun
