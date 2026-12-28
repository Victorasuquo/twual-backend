from __future__ import annotations

import json
import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .config import get_settings
from .observability import record_request
from .redis_client import redis_client

logger = logging.getLogger("twual.http")


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("request_failed", extra={"request_id": request_id, "path": request.url.path})
            try:
                import sentry_sdk

                sentry_sdk.capture_exception()
            except ImportError:
                pass
            response = JSONResponse({"detail": "Internal server error", "request_id": request_id}, status_code=500)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if get_settings().app_env.lower() == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        logger.info(json.dumps({"request_id": request_id, "method": request.method, "path": request.url.path, "status": response.status_code, "duration_ms": duration_ms}))
        record_request(request.method, request.url.path, response.status_code, time.perf_counter() - started)
        return response


class RedisRateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        settings = get_settings()
        if not settings.rate_limit_enabled or request.url.path.endswith("/health/live"):
            return await call_next(request)
        if settings.app_env.lower() == "development" and request.client is None:
            return await call_next(request)
        key = f"twual:rate:{request.client.host if request.client else 'unknown'}:{int(time.time() // 60)}"
        try:
            count = await redis_client().incr(key)
            if count == 1:
                await redis_client().expire(key, 70)
            if count > settings.rate_limit_per_minute:
                return JSONResponse({"detail": "Too many requests"}, status_code=429, headers={"Retry-After": "60"})
        except Exception:  # noqa: BLE001 - production fails closed; dev remains available.
            if settings.app_env.lower() == "production":
                return JSONResponse({"detail": "Rate limiting unavailable"}, status_code=503)
        return await call_next(request)
