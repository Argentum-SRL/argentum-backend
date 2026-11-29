# -*- coding: utf-8 -*-
"""
Pruebas de la puerta única de billeteras de inversión (TI.1, TI.2, TI.3).
Usa SQLite en memoria con dos usuarios y tres billeteras.
"""
from __future__ import annotations

import sqlite3
import uuid
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.billetera import Billetera, EstadoBilletera
from app.models.usuario import (
    AuthProvider,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services.definiciones_service import (
    cond_billetera_inversion,
    cond_billetera_operativa,
    es_billetera_de_inversion,
    ids_billeteras_inversion,
)


@pytest.fixture
def escenario_inversion(monkeypatch):
    """Crea base SQLite con usuario U (A normal, B inversión) y usuario V (C inversión)."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid = types.Uuid.bind_processor

    def _safe_uuid(self, dialect):
        proc = orig_uuid(self, dialect)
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

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={
            "check_same_thread": False,
        },
        poolclass=StaticPool,
    )
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db: Session = session_cls()

    u = Usuario(
        id=uuid4(),
        email="ti_u@argentum.com",
        nombre="Usuario U",
        password_hash="x",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        auth_provider=AuthProvider.EMAIL,
    )
    v = Usuario(
        id=uuid4(),
        email="ti_v@argentum.com",
        nombre="Usuario V",
        password_hash="x",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        auth_provider=AuthProvider.EMAIL,
    )
    db.add_all([u, v])
    db.flush()

    b_a = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Normal A",
        moneda=Moneda.ARS,
        saldo_actual=Decimal("1000.00"),
        saldo_inicial=Decimal("1000.00"),
        es_inversion=False,
        estado=EstadoBilletera.ACTIVA,
    )
    b_b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Inversión B",
        moneda=Moneda.ARS,
        saldo_actual=Decimal("5000.00"),
        saldo_inicial=Decimal("5000.00"),
        es_inversion=True,
        estado=EstadoBilletera.ACTIVA,
    )
    b_c = Billetera(
        id=uuid4(),
        usuario_id=v.id,
        nombre="Inversión C",
        moneda=Moneda.ARS,
        saldo_actual=Decimal("9000.00"),
        saldo_inicial=Decimal("9000.00"),
        es_inversion=True,
        estado=EstadoBilletera.ACTIVA,
    )
    db.add_all([b_a, b_b, b_c])
    db.commit()

    try:
        yield db, u, v, b_a, b_b, b_c
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        if not had_sqlite:
            if (
                hasattr(JSONB, "_compiler_dispatcher")
                and hasattr(JSONB._compiler_dispatcher, "specs")
            ):
                JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def test_ti1_es_billetera_de_inversion(escenario_inversion) -> None:
    """TI.1: es_billetera_de_inversion devuelve True en B, False en A y False en None."""
    _, _, _, b_a, b_b, _ = escenario_inversion
    assert es_billetera_de_inversion(b_b) is True
    assert es_billetera_de_inversion(b_a) is False
    assert es_billetera_de_inversion(None) is False


def test_ti2_ids_billeteras_inversion(escenario_inversion) -> None:
    """TI.2: ids_billeteras_inversion(db, U) devuelve solo {B.id}."""
    db, u, _, _, b_b, _ = escenario_inversion
    assert ids_billeteras_inversion(db, u.id) == {b_b.id}


def test_ti3_condiciones_billetera_operativa_e_inversion(escenario_inversion) -> None:
    """TI.3: cond_billetera_operativa -> {A.id}, cond_billetera_inversion -> {B.id}."""
    db, u, _, b_a, b_b, _ = escenario_inversion
    ids_op = set(
        db.execute(
            select(Billetera.id).where(
                Billetera.usuario_id == u.id,
                cond_billetera_operativa(),
            )
        ).scalars().all()
    )
    ids_inv = set(
        db.execute(
            select(Billetera.id).where(
                Billetera.usuario_id == u.id,
                cond_billetera_inversion(),
            )
        ).scalars().all()
    )
    assert ids_op == {b_a.id}
    assert ids_inv == {b_b.id}
