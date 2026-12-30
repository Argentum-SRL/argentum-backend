import contextvars
import time
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
import structlog
from app.core.config import settings

db_query_duration_var: contextvars.ContextVar[list[float] | None] = contextvars.ContextVar("db_query_duration_var", default=None)
db_logger = structlog.get_logger("database")

from app.core.entorno import opciones_conexion

if settings.DATABASE_URL.lower().startswith("sqlite"):
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.ext.compiler import compiles

    if not hasattr(JSONB, "_compiler_dispatcher") or "sqlite" not in getattr(JSONB._compiler_dispatcher, "specs", {}):
        @compiles(JSONB, "sqlite")
        def _compile_jsonb_sqlite(type_, compiler, **kw):
            return "TEXT"

connect_args = opciones_conexion(settings.DATABASE_URL)

engine = create_engine(
    settings.DATABASE_URL,
    pool_size=20,
    max_overflow=40,
    pool_recycle=3600,
    pool_pre_ping=True,
    connect_args=connect_args,
    hide_parameters=True,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@event.listens_for(engine, "before_cursor_execute")
def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    conn.info.setdefault("query_start_times", []).append(time.perf_counter())


@event.listens_for(engine, "after_cursor_execute")
def after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    start_times = conn.info.get("query_start_times")
    if start_times:
        start_time = start_times.pop()
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
    else:
        elapsed_ms = 0.0

    # Acumular tiempo de base de datos en el ContextVar (contenedor mutable compartido)
    container = db_query_duration_var.get()
    if container is not None:
        container[0] += elapsed_ms

    # Logging con structlog respetando seguridad de datos
    stmt_type = statement.strip().split()[0].upper() if statement else "UNKNOWN"
    if settings.ENVIRONMENT == "development":
        stmt_preview = statement.strip().replace("\n", " ")[:200]
        db_logger.debug(
            "db_query",
            statement_type=stmt_type,
            statement=stmt_preview,
            duration_ms=round(elapsed_ms, 2),
        )
    else:
        db_logger.debug(
            "db_query",
            statement_type=stmt_type,
            duration_ms=round(elapsed_ms, 2),
        )


@event.listens_for(engine, "handle_error")
def handle_error(exception_context):
    conn = exception_context.connection
    if conn:
        start_times = conn.info.get("query_start_times")
        if start_times:
            start_time = start_times.pop()
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            container = db_query_duration_var.get()
            if container is not None:
                container[0] += elapsed_ms


class Base(DeclarativeBase):
    pass


@event.listens_for(Session, "after_flush")
def _anotar_apartados(session, flush_context):
    """D-AP: anota las cuentas cuyos movimientos o metas cambiaron."""
    from app.services.apartado_proposito_service import anotar_cambios

    anotar_cambios(session)


@event.listens_for(Session, "after_flush_postexec")
def _recalcular_apartados(session, flush_context):
    """D-AP: vuelve a deducir para qué es cada apartado anotado."""
    from app.services.apartado_proposito_service import recalcular_anotados

    recalcular_anotados(session)


@event.listens_for(Session, "after_flush")
def _anotar_inicios_mes(session, flush_context):
    """S3: anota a las personas cuyos ingresos cambiaron."""
    from app.services.mes_persona_service import anotar_cambios

    anotar_cambios(session)


@event.listens_for(Session, "before_commit")
def _revisar_inicios_mes(session):
    """S3: revisa los comienzos de mes de las personas anotadas."""
    from app.services.mes_persona_service import revisar_anotados

    revisar_anotados(session)


@event.listens_for(Session, "after_soft_rollback")
def _limpiar_inicios_mes_rollback(session, previous_transaction):
    """S3: descarta usuarios anotados si se deshace la transacción principal."""
    from app.services.mes_persona_service import limpiar_anotados_si_rollback

    limpiar_anotados_si_rollback(session)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
