import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import configured_cors_origins, get_settings, validate_production_config
from .db import database_ready, init_db
from .middleware import RedisRateLimitMiddleware, RequestContextMiddleware
from .mongo import close_mongo, mongo_ready
from .observability import configure_error_tracking
from .redis_client import close_redis, redis_ready
from .routes import router


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    validate_production_config(settings)
    if settings.require_remote_databases or settings.is_production:
        if not await database_ready() or not await mongo_ready() or not await redis_ready():
            raise RuntimeError("Configured remote databases are not reachable")
    elif settings.is_development:
        await init_db()
    try:
        yield
    finally:
        await close_mongo()
        await close_redis()


settings = get_settings()
configure_error_tracking()
# Interactive docs and the schema are development aids; production does not publish them.
_docs = {"docs_url": None, "redoc_url": None, "openapi_url": None} if settings.is_production else {}
app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan, **_docs)
logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO), format="%(message)s")
app.add_middleware(RequestContextMiddleware)
app.add_middleware(RedisRateLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_cors_origins(settings),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router, prefix=settings.api_prefix)
