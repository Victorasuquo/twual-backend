from __future__ import annotations

from datetime import datetime, timedelta, timezone

from motor.motor_asyncio import AsyncIOMotorClient

from .config import get_settings

_client: AsyncIOMotorClient | None = None


def mongo_client() -> AsyncIOMotorClient:
    global _client
    settings = get_settings()
    if not settings.mongodb_url:
        raise RuntimeError("MONGODB_URL is not configured")
    if _client is None:
        _client = AsyncIOMotorClient(
            settings.mongodb_url,
            serverSelectionTimeoutMS=settings.mongo_server_selection_timeout_ms,
            maxPoolSize=settings.mongo_max_pool_size,
            minPoolSize=settings.mongo_min_pool_size,
            retryWrites=True,
        )
    return _client


async def mongo_ready() -> bool:
    try:
        await mongo_client().admin.command("ping")
        return True
    except Exception:  # noqa: BLE001 - readiness must never leak driver exceptions.
        return False


async def store_source_snapshot(source_url: str, body: bytes, content_type: str, digest: str) -> str:
    document = {
        "source_url": source_url,
        "content_hash": digest,
        "content_type": content_type,
        "body": body.decode("utf-8", errors="ignore"),
        "fetched_at": datetime.now(timezone.utc),
        "schema_version": 1,
    }
    result = await mongo_client()[get_settings().mongodb_database].source_snapshots.insert_one(document)
    return f"mongo:{result.inserted_id}"


async def enforce_snapshot_retention(days: int) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    result = await mongo_client()[get_settings().mongodb_database].source_snapshots.delete_many({"fetched_at": {"$lt": cutoff}})
    return int(result.deleted_count)


async def close_mongo() -> None:
    global _client
    if _client is not None:
        _client.close()
        _client = None


def reset_mongo_client() -> None:
    """Forget the client without touching its event loop (used at the start of Celery tasks)."""
    global _client
    _client = None
