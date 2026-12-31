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
# Rate limits use a real Redis when one is running locally, which would make the suite
# flaky; tests that exercise rate limiting enable it explicitly with a fake Redis.
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
os.environ["BILLING_COMPANY_NAME"] = "Lumicoria"  # tests assert the parent-company billing copy, whatever a local .env says

# Never read the developer's .env: real keys there (storage, Google, payments) change behaviour.
import app.config as _config

_config.Settings.model_config["env_file"] = None
_config.get_settings.cache_clear()
