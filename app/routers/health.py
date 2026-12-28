import hmac

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
)
from fastapi.responses import PlainTextResponse

from ..config import get_settings
from ..db import database_ready
from ..mongo import mongo_ready
from ..observability import metrics_payload
from ..redis_client import redis_ready

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    postgres = await database_ready()
    mongo = await mongo_ready() if get_settings().mongodb_url else False
    redis = await redis_ready()
    remote_required = get_settings().require_remote_databases or get_settings().is_production
    ready = postgres and (mongo or not remote_required) and (redis or not remote_required)
    return {"status": "ok" if ready else "degraded", "service": "twual-api", "postgres": "ok" if postgres else "down", "mongo": "ok" if mongo else "down", "redis": "ok" if redis else "down"}


@router.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok", "service": "twual-api"}


@router.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
async def metrics(authorization: str | None = Header(default=None)) -> PlainTextResponse:
    settings = get_settings()
    if not settings.metrics_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    if settings.metrics_token:
        scheme, _, supplied = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode(), settings.metrics_token.encode()):
            raise HTTPException(status_code=401, detail="Metrics token required", headers={"WWW-Authenticate": "Bearer"})
    elif settings.is_production:
        raise HTTPException(status_code=404, detail="Not found")
    payload, content_type = metrics_payload()
    return PlainTextResponse(payload.decode("utf-8"), media_type=content_type.split(";", 1)[0])


@router.get("/health/ready")
async def ready() -> dict[str, str]:
    result = await health()
    if result["status"] != "ok":
        raise HTTPException(status_code=503, detail=result)
    return result
