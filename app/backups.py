from __future__ import annotations

import json
from datetime import datetime, timezone

from botocore.exceptions import ClientError

from .config import get_settings
from .storage import read_private_object


async def backup_manifest_status() -> dict[str, object]:
    settings = get_settings()
    try:
        payload = json.loads((await read_private_object(settings.backup_manifest_key)).decode("utf-8"))
        completed_at = datetime.fromisoformat(str(payload["completed_at"]))
        if completed_at.tzinfo is None:
            completed_at = completed_at.replace(tzinfo=timezone.utc)
        age_hours = round((datetime.now(timezone.utc) - completed_at).total_seconds() / 3600, 2)
        healthy = age_hours <= settings.backup_max_age_hours
        return {"status": "ok" if healthy else "stale", "completed_at": completed_at.isoformat(), "age_hours": age_hours, "manifest_key": settings.backup_manifest_key, "run_id": payload.get("run_id")}
    except FileNotFoundError:
        return {"status": "missing", "manifest_key": settings.backup_manifest_key}
    except (ClientError, KeyError, TypeError, ValueError, OSError, RuntimeError):
        return {"status": "invalid", "manifest_key": settings.backup_manifest_key}
