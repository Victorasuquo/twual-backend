"""Publish a small backup completion marker.

Managed Supabase and MongoDB backup jobs should invoke this after their backup
completion callback. The API uses the marker for freshness alerting; it does
not treat the marker as a substitute for provider-side backups.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from uuid import uuid4

from app.config import get_settings
from app.storage import store_private_object


async def publish() -> None:
    settings = get_settings()
    payload = {
        "run_id": os.getenv("BACKUP_RUN_ID", str(uuid4())),
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "provider": os.getenv("BACKUP_PROVIDER", "managed"),
    }
    await store_private_object(settings.backup_manifest_key, json.dumps(payload).encode(), "application/json")
    print(json.dumps(payload))


if __name__ == "__main__":
    asyncio.run(publish())
