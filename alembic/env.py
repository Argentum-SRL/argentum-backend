from logging.config import fileConfig

from sqlalchemy import pool, create_engine, text
from alembic import context

from app.core.config import settings
from app.core.database import Base
import app.models  # noqa: F401  # Ensure all SQLAlchemy models are registered for autogenerate.

# Import all models here so Alembic can detect them for autogenerate
# from app.models import user, wallet, transaction  # uncomment as you add models

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# Lista cerrada de tablas sin modelo ORM ignoradas por alembic check (D-J3R):
# - alembic_version: tabla interna de control de revisiones de Alembic.
# - respaldo_categorias_a5f6: respaldo con datos reales para downgrade a5f6a7b8c9d0.
# - respaldo_periodos_a6b7: respaldo con datos reales para downgrade a6b7c8d9e0f2
#   y tests/pg/test_presupuestos_periodo_unico_pg.py.
TABLAS_IGNORADAS_ALEMBIC: frozenset[str] = frozenset(
    {
        "alembic_version",
        "respaldo_categorias_a5f6",
        "respaldo_periodos_a6b7",
    }
)


def include_object(object_, name, type_, reflected, compare_to):
    """Ignora solo las tablas exactas listadas en TABLAS_IGNORADAS_ALEMBIC."""
    if type_ == "table" and name in TABLAS_IGNORADAS_ALEMBIC:
        return False
    return True


def run_migrations_offline() -> None:
    is_postgres = settings.DATABASE_URL.lower().startswith("postgres")
    context_kwargs = {
        "url": settings.DATABASE_URL,
        "target_metadata": target_metadata,
        "include_object": include_object,
        "literal_binds": True,
        "dialect_opts": {"paramstyle": "named"},
    }
    if is_postgres:
        context_kwargs["version_table_schema"] = "public"

    context.configure(**context_kwargs)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    is_postgres = settings.DATABASE_URL.lower().startswith("postgres")
    connect_args = {}
    if is_postgres:
        connect_args["options"] = "-csearch_path=public"

    connectable = create_engine(
        settings.DATABASE_URL,
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    with connectable.connect() as connection:
        context_kwargs = {
            "connection": connection,
            "target_metadata": target_metadata,
            "include_object": include_object,
        }
        if is_postgres or connection.dialect.name == "postgresql":
            connection.execute(text("SET search_path TO public"))
            connection.commit()
            context_kwargs["version_table_schema"] = "public"

        context.configure(**context_kwargs)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
