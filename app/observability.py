from __future__ import annotations

import logging

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from .config import get_settings

logger = logging.getLogger("twual.observability")
REQUESTS = Counter("twual_http_requests_total", "HTTP requests", ["method", "path", "status"])
REQUEST_LATENCY = Histogram("twual_http_request_duration_seconds", "HTTP request latency", ["method", "path"])
BACKGROUND_TASKS = Counter("twual_background_tasks_total", "Background task outcomes", ["task", "status"])


def record_request(method: str, path: str, status: int, duration_seconds: float) -> None:
    if not get_settings().metrics_enabled:
        return
    REQUESTS.labels(method=method, path=path, status=str(status)).inc()
    REQUEST_LATENCY.labels(method=method, path=path).observe(duration_seconds)


def record_task(task: str, status: str) -> None:
    if get_settings().metrics_enabled:
        BACKGROUND_TASKS.labels(task=task, status=status).inc()


def metrics_payload() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST


def configure_error_tracking() -> None:
    settings = get_settings()
    if not settings.error_tracking_dsn:
        return
    try:
        import sentry_sdk

        sentry_sdk.init(
            dsn=settings.error_tracking_dsn,
            traces_sample_rate=settings.error_tracking_sample_rate,
            send_default_pii=False,
            environment=settings.app_env,
        )
    except Exception:
        logger.exception("error_tracking_initialization_failed")
