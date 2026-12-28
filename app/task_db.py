"""Per-task database access for Celery.

Celery tasks are sync and each runs its coroutine in a fresh `asyncio.run` loop. The app-wide
engine in `app.db` holds pooled asyncpg connections bound to whichever loop first used them, so
reusing it across tasks fails with "attached to a different loop". Each task therefore builds its
own NullPool engine and disposes it when the coroutine finishes, and resets the Mongo and Redis
client singletons so they are rebuilt on the new loop.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TypeVar

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from .db import database_engine_config
from .mongo import close_mongo, reset_mongo_client
from .redis_client import close_redis, reset_redis_client

logger = logging.getLogger(__name__)

T = TypeVar("T")
SessionFactory = async_sessionmaker[AsyncSession]


def create_task_engine(raw_url: str | None = None) -> AsyncEngine:
    url, connect_args = database_engine_config(raw_url)
    return create_async_engine(url, poolclass=NullPool, connect_args=connect_args)


@asynccontextmanager
async def task_sessionmaker(raw_url: str | None = None) -> AsyncIterator[SessionFactory]:
    """Yield a sessionmaker bound to a fresh NullPool engine; always dispose it afterwards."""
    engine = create_task_engine(raw_url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def run_task(func: Callable[[SessionFactory], Awaitable[T]]) -> T:
    """Run `func(sessionmaker)` in a fresh event loop with a per-task engine and clients."""

    async def runner() -> T:
        reset_mongo_client()
        reset_redis_client()
        try:
            async with task_sessionmaker() as sessions:
                return await func(sessions)
        finally:
            # Clients created on this loop must not leak into the next task's loop.
            for close in (close_redis, close_mongo):
                try:
                    await close()
                except Exception as exc:  # noqa: BLE001 - cleanup must not mask the task result.
                    logger.warning("Closing %s after task failed: %s", close.__name__, exc)
            reset_mongo_client()
            reset_redis_client()

    return asyncio.run(runner())
