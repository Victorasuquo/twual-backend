from app.db import database_engine_config, unique_prepared_statement_name


def test_supabase_url_is_normalised_for_asyncpg_ssl() -> None:
    url, connect_args = database_engine_config(
        "postgresql://postgres.project:secret@aws-0-region.pooler.supabase.com:5432/postgres?sslmode=require"
    )
    assert url.startswith("postgresql+asyncpg://")
    assert "sslmode" not in url
    assert connect_args == {"ssl": "require"}


def test_supabase_transaction_pooler_disables_statement_caches() -> None:
    url, connect_args = database_engine_config(
        "postgres://postgres.project:secret@aws-0-region.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    assert url.startswith("postgresql+asyncpg://")
    assert connect_args["ssl"] == "require"
    assert connect_args["statement_cache_size"] == 0
    assert connect_args["prepared_statement_cache_size"] == 0
    assert connect_args["prepared_statement_name_func"] is unique_prepared_statement_name
    assert unique_prepared_statement_name() != unique_prepared_statement_name()


def test_sqlite_url_has_no_pooler_args() -> None:
    _, connect_args = database_engine_config("sqlite+aiosqlite:///./x.db")
    assert connect_args == {}
