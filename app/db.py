import logging
from collections.abc import AsyncGenerator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from .config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def unique_prepared_statement_name() -> str:
    """PgBouncer (transaction mode) may route each statement to a different server
    connection, so prepared statement names must never collide across clients."""
    return f"__asyncpg_{uuid4()}__"


def uses_transaction_pooler(url: str) -> bool:
    """Supabase's transaction pooler (Supavisor/PgBouncer) listens on port 6543."""
    try:
        port = urlsplit(url).port
    except ValueError:
        return False
    return port == 6543


def database_engine_config(raw_url: str | None = None) -> tuple[str, dict]:
    url = raw_url or get_settings().database_url
    if url.startswith("postgres://"):
        url = "postgresql://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    connect_args: dict = {}
    if "asyncpg" in url:
        parsed = urlsplit(url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        sslmode = query.pop("sslmode", None)
        if sslmode in {"require", "verify-ca", "verify-full"}:
            connect_args["ssl"] = "require"
        if uses_transaction_pooler(url):
            # https://docs.sqlalchemy.org/en/20/dialects/postgresql.html#prepared-statement-name-with-pgbouncer
            connect_args["statement_cache_size"] = 0
            connect_args["prepared_statement_cache_size"] = 0
            connect_args["prepared_statement_name_func"] = unique_prepared_statement_name
        url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
    return url, connect_args


engine_url, engine_connect_args = database_engine_config()
engine = create_async_engine(engine_url, pool_pre_ping=True, connect_args=engine_connect_args)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session


async def init_db() -> None:
    from . import models  # noqa: F401

    if not get_settings().uses_sqlite:
        # Postgres (even from a laptop) is only ever built by `alembic upgrade head`. create_all here
        # would make tables without an alembic_version row, and the next migration would then fail.
        logger.info("database schema is managed by Alembic; run `alembic upgrade head` if it is new")
        return
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.run_sync(_add_missing_sqlite_columns)


def _add_missing_sqlite_columns(connection) -> None:
    """Development only (SQLite + create_all): add columns the models gained since the local database
    was created. create_all never alters existing tables, so an old ./twual.db would otherwise fail
    with "no such column". Staging and production use Alembic migrations, never this."""
    import logging

    from sqlalchemy import inspect, text

    inspector = inspect(connection)
    for table in Base.metadata.sorted_tables:
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            ddl = column.type.compile(dialect=connection.dialect)
            default = column.server_default.arg if column.server_default is not None else None
            default_sql = default.text if hasattr(default, "text") else (f"'{default}'" if isinstance(default, str) else None)
            if not column.nullable and default_sql is None:
                logging.getLogger("twual.db").warning("dev_schema_column_skipped %s.%s (NOT NULL without default)", table.name, column.name)
                continue
            clause = f" NOT NULL DEFAULT {default_sql}" if not column.nullable else (f" DEFAULT {default_sql}" if default_sql else "")
            connection.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {ddl}{clause}'))
            logging.getLogger("twual.db").warning("dev_schema_column_added %s.%s", table.name, column.name)
        for index in table.indexes:
            if index.name not in {item["name"] for item in inspector.get_indexes(table.name)}:
                index.create(connection, checkfirst=True)


async def database_ready() -> bool:
    from sqlalchemy import text

    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001 - readiness must never leak driver exceptions.
        return False
