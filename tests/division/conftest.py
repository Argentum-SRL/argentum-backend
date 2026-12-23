"""
Fixture de los tests de división de gastos (7.14): la misma base SQLite en memoria de los tests
de deudas. Ningún test de división usa la base real ni llama afuera.
"""
from __future__ import annotations

from tests.deudas.conftest import sdb_fixture

__all__ = ["sdb_fixture"]
