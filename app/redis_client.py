from __future__ import annotations

from redis.asyncio import Redis, from_url

from .config import get_settings

_client: Redis | None = None


def redis_client() -> Redis:
    global _client
    if _client is None:
        settings = get_settings()
        _client = from_url(settings.redis_url, decode_responses=True)
    return _client


async def redis_ready() -> bool:
    try:
        return bool(await redis_client().ping())
    except Exception:  # noqa: BLE001 - readiness must never leak driver errors.
        return False


async def close_redis() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def reset_redis_client() -> None:
    """Forget the client without touching its event loop (used at the start of Celery tasks)."""
    global _client
    _client = None
