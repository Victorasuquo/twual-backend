"""The migrations (what staging and production run) must agree with the models.

The rest of the suite builds its schema with create_all, so a migration that forgets a
server default goes unnoticed until Postgres rejects an INSERT (checkout returned 500
because subscriptions.updated_at was NOT NULL with no default).
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from app import models  # noqa: F401 - registers every table on Base.metadata
from app.db import Base

ROOT = Path(__file__).resolve().parents[1]


def test_migrated_schema_has_every_model_server_default(tmp_path: Path) -> None:
    db_file = tmp_path / "migrated.db"
    # Explicit DATABASE_URL: an environment variable beats any developer .env (which may point
    # at a real database), so this can only ever touch the temp file.
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{db_file}", "APP_ENV": "development"}
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180, check=False)
    assert result.returncode == 0, result.stderr[-2000:]

    assert len(Base.metadata.sorted_tables) > 30, "models not loaded: the check would pass vacuously"
    with sqlite3.connect(db_file) as conn:
        problems = []
        for table in Base.metadata.sorted_tables:
            columns = {row[1]: row for row in conn.execute(f"PRAGMA table_info('{table.name}')")}
            for column in table.columns:
                row = columns.get(column.name)
                if row is None:
                    problems.append(f"{table.name}.{column.name} is missing from the migrations")
                    continue
                _, _, _, notnull, default, _ = row
                if notnull and default is None and column.server_default is not None and column.default is None:
                    problems.append(f"{table.name}.{column.name} is NOT NULL and the model relies on a server default the migrations never set")
    assert not problems, "\n".join(problems)
