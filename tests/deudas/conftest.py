"""
Fixture de los tests de deudas (7.1): base SQLite en memoria con todas las tablas. Ningún test
de deudas usa la base real ni llama afuera. Las altas mínimas están en ayuda_deudas.py.
"""
from __future__ import annotations

import sqlite3
import uuid

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base


@compiles(JSONB, "sqlite")
def _jsonb_en_sqlite(type_, compiler, **kw):
    """En SQLite las columnas JSONB se guardan como texto."""
    return "TEXT"


@pytest.fixture(name="sdb")
def sdb_fixture(monkeypatch):
    """Sesión SQLite en memoria con todas las tablas y claves foráneas activas."""
    original = types.Uuid.bind_processor

    def _seguro(self, dialect):
        proc = original(self, dialect)
        if proc is None:
            return None

        def process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return process

    monkeypatch.setattr(types.Uuid, "bind_processor", _seguro)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def _foreign_keys(dbapi_connection, _registro):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    sesion = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    yield sesion
    sesion.close()
    engine.dispose()
