from app.db import database_engine_config


def test_supabase_url_is_normalised_for_asyncpg_ssl() -> None:
    url, connect_args = database_engine_config(
        "postgresql://postgres.project:secret@aws-0-region.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    assert url.startswith("postgresql+asyncpg://")
    assert "sslmode" not in url
    assert connect_args == {"ssl": "require"}
