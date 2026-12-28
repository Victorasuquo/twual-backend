"""Run every test session against a fresh SQLite file, never the developer's ./twual.db.

This must run before `app` is imported, because settings and the engine are created at
import time.
"""

import os
import tempfile
from pathlib import Path

_db_dir = Path(tempfile.mkdtemp(prefix="twual-tests-"))
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_db_dir / 'test.db'}"
os.environ.setdefault("APP_ENV", "development")
