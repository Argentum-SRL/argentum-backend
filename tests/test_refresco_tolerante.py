"""
Tests para clasificar_tabla en refrescar_base_local.py.
Verifica la clasificación de tablas toleradas, iguales o con diferencia.
"""
import pytest
from scripts.local.refrescar_base_local import clasificar_tabla


@pytest.mark.parametrize(
    "tabla, cnt_prod, cnt_local, esperado",
    [
        ("transacciones", 1585, 1585, "OK"),
        ("ejecuciones_jobs", 5886, 5885, "TOLERADA"),
        ("user_refresh_tokens", 125, 120, "TOLERADA"),
        ("user_refresh_tokens", 126, 120, "DIFERENCIA"),
        ("ejecuciones_jobs", 5885, 5886, "DIFERENCIA"),
        ("transacciones", 1586, 1585, "DIFERENCIA"),
        ("ejecuciones_jobs", 10, -1, "DIFERENCIA"),
    ],
)
def test_clasificar_tabla(tabla: str, cnt_prod: int, cnt_local: int, esperado: str):
    """Verifica los casos exactos de clasificación requeridos."""
    assert clasificar_tabla(tabla, cnt_prod, cnt_local) == esperado


# 3.3b (16/12/2026): producción marca columnas nuevas con la opción pg_attver, que el
# PostgreSQL local no conoce; el refresco las quita antes de cargar el volcado.
from scripts.local.refrescar_base_local import errores_de_psql, quitar_opciones_pg_attver

_SQL_VOLCADO = (
    "CREATE TABLE public.contenedores (\n"
    "    id uuid NOT NULL\n"
    ");\n"
    "ALTER TABLE ONLY public.contenedores ALTER COLUMN id SET (pg_attver=2901166336);\n"
    "ALTER TABLE public.billeteras ALTER COLUMN tope_tasa SET (pg_attver=12);\r\n"
    "ALTER TABLE ONLY public.metas ALTER COLUMN nombre SET (n_distinct=100);\n"
    "COPY public.notas (texto) FROM stdin;\n"
    "ALTER TABLE ONLY public.contenedores ALTER COLUMN id SET (pg_attver=1);\n"
    "\\.\n"
    "ALTER TABLE ONLY public.metas_cuentas ALTER COLUMN meta_id SET (pg_attver=7);\n"
)


def test_quitar_opciones_pg_attver_solo_fuera_de_los_datos():
    limpio, quitadas = quitar_opciones_pg_attver(_SQL_VOLCADO)
    assert quitadas == 3
    assert "SET (pg_attver=2901166336)" not in limpio
    assert "SET (pg_attver=12)" not in limpio
    assert "SET (pg_attver=7)" not in limpio
    # El dato dentro de COPY queda tal cual, y otras opciones de columna también.
    assert "FROM stdin;\nALTER TABLE ONLY public.contenedores ALTER COLUMN id SET (pg_attver=1);\n\\.\n" in limpio
    assert "ALTER COLUMN nombre SET (n_distinct=100);" in limpio
    assert limpio.startswith("CREATE TABLE public.contenedores (\n    id uuid NOT NULL\n);\n")


def test_quitar_opciones_pg_attver_sin_nada_para_quitar_deja_igual():
    sql = "CREATE TABLE public.x (id integer);\nALTER TABLE ONLY public.x ADD CONSTRAINT x_pkey PRIMARY KEY (id);\n"
    assert quitar_opciones_pg_attver(sql) == (sql, 0)


def test_errores_de_psql_detecta_error_y_fatal():
    stderr = (
        "psql:x.sql:10: NOTICE:  algo\n"
        "psql:x.sql:20: ERROR:  no existe la relación «public.billeteras»\n"
        "psql: FATAL:  la autentificación falló\n"
    )
    assert errores_de_psql(stderr) == [
        "psql:x.sql:20: ERROR:  no existe la relación «public.billeteras»",
        "psql: FATAL:  la autentificación falló",
    ]
    assert errores_de_psql("") == []
