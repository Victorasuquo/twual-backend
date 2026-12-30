from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import time
import uuid

from fastapi import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .config import Settings, get_settings
from .observability import record_request
from .redis_client import redis_client

logger = logging.getLogger("twual.http")

EMAIL_LIMIT = 5
EMAIL_WINDOW_SECONDS = 15 * 60


class RateLimitUnavailable(Exception):
    """Redis could not be reached while enforcing a limit."""


def route_label(request: Request) -> str:
    """Low-cardinality metrics label: the matched route template, never the raw path."""
    route = request.scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    return template or "unmatched"


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request_id = request_id[:128]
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
        if get_settings().is_production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        label = route_label(request)
        logger.info(json.dumps({"request_id": request_id, "method": request.method, "path": request.url.path, "route": label, "status": response.status_code, "duration_ms": duration_ms}))
        record_request(request.method, label, response.status_code, time.perf_counter() - started)
        return response


def _trusted_networks(settings: Settings) -> tuple[bool, list[ipaddress.IPv4Network | ipaddress.IPv6Network]]:
    trust_all = False
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in settings.forwarded_allow_ips.split(","):
        item = item.strip()
        if not item:
            continue
        if item == "*":
            trust_all = True
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("ignoring invalid FORWARDED_ALLOW_IPS entry %r", item)
    return trust_all, networks


def _is_trusted(host: str, trust_all: bool, networks: list) -> bool:
    if trust_all:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in networks)


def client_ip(request: Request, settings: Settings | None = None) -> str:
    """The client address, honouring X-Forwarded-For only from trusted proxies.

    Walks the forwarded chain from the right and returns the first hop that is not a
    trusted proxy, so a client cannot spoof its address by prepending entries.
    """
    current = settings or get_settings()
    peer = request.client.host if request.client else "unknown"
    trust_all, networks = _trusted_networks(current)
    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded or not _is_trusted(peer, trust_all, networks):
        return peer
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop, trust_all, networks):
            return hop[:64]
    return hops[0][:64] if hops else peer


async def _hit(key: str, window_seconds: int) -> tuple[int, int]:
    """Increment a fixed-window counter. Returns (count, seconds until reset)."""
    try:
        client = redis_client()
        count = int(await client.incr(key))
        if count == 1:
            await client.expire(key, window_seconds + 5)
        ttl = int(await client.ttl(key))
    except Exception as exc:
        raise RateLimitUnavailable from exc
    return count, max(1, min(ttl if ttl > 0 else window_seconds, window_seconds))


async def _peek(key: str) -> tuple[int, int]:
    try:
        client = redis_client()
        value = await client.get(key)
        ttl = int(await client.ttl(key)) if value else 0
    except Exception as exc:
        raise RateLimitUnavailable from exc
    return int(value or 0), max(1, ttl)


def _exempt(path: str, settings: Settings) -> bool:
    prefix = settings.api_prefix.rstrip("/")
    return path in {
        f"{prefix}/billing/paystack/webhook",
        f"{prefix}/billing/flutterwave/webhook",
        f"{prefix}/health",
        f"{prefix}/health/live",
        f"{prefix}/health/ready",
    } or path.endswith("/health/live")


def _too_many(retry_after: int) -> JSONResponse:
    return JSONResponse({"detail": "Too many requests"}, status_code=429, headers={"Retry-After": str(retry_after)})


class RedisRateLimitMiddleware(BaseHTTPMiddleware):
    """Per-IP limits: a general bucket, plus a stricter one for /auth/*.

    Paystack webhooks and health checks are never limited (so they also fail open when
    Redis is down). Everything else fails closed with 503 in production.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        settings = get_settings()
        path = request.url.path
        if not settings.rate_limit_enabled or _exempt(path, settings) or request.method == "OPTIONS":
            return await call_next(request)
        if settings.is_development and request.client is None:
            return await call_next(request)
        ip = client_ip(request, settings)
        minute = int(time.time() // 60)
        buckets = [(f"twual:rate:{ip}:{minute}", settings.rate_limit_per_minute)]
        if path.startswith(f"{settings.api_prefix.rstrip('/')}/auth/"):
            buckets.append((f"twual:rate:auth:{ip}:{minute}", settings.auth_rate_limit_per_minute))
        try:
            for key, limit in buckets:
                count, retry_after = await _hit(key, 60)
                if count > limit:
                    return _too_many(retry_after)
        except RateLimitUnavailable:
            if settings.is_production:
                return JSONResponse({"detail": "Rate limiting unavailable"}, status_code=503, headers={"Retry-After": "5"})
        return await call_next(request)


def _email_key(scope: str, email: str) -> str:
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]
    return f"twual:rate:email:{scope}:{digest}:{int(time.time() // EMAIL_WINDOW_SECONDS)}"


def _unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="Rate limiting unavailable", headers={"Retry-After": "5"})


async def enforce_email_limit(scope: str, email: str, *, limit: int = EMAIL_LIMIT) -> None:
    """Count one attempt for this email and raise 429 once the 15-minute budget is spent."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    try:
        count, retry_after = await _hit(_email_key(scope, email), EMAIL_WINDOW_SECONDS)
    except RateLimitUnavailable:
        if settings.is_production:
            raise _unavailable() from None
        return
    if count > limit:
        raise HTTPException(status_code=429, detail="Too many attempts. Try again later.", headers={"Retry-After": str(retry_after)})


async def check_email_limit(scope: str, email: str, *, limit: int = EMAIL_LIMIT) -> None:
    """Raise 429 if this email has already used its budget (without counting an attempt)."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    try:
        count, retry_after = await _peek(_email_key(scope, email))
    except RateLimitUnavailable:
        if settings.is_production:
            raise _unavailable() from None
        return
    if count >= limit:
        raise HTTPException(status_code=429, detail="Too many attempts. Try again later.", headers={"Retry-After": str(retry_after)})


async def record_email_failure(scope: str, email: str) -> None:
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    try:
        await _hit(_email_key(scope, email), EMAIL_WINDOW_SECONDS)
    except RateLimitUnavailable:
        return
