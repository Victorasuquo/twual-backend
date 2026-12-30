"""Landing-page hero lines from the public Google Sheet (workstream D).

The sheet's "Website Metrics" tab holds one sentence per row in column B from row 23
("1,385 opportunities are open right now"). `refresh_site_metrics` is called daily by the
beat schedule (workstream B) and once on demand when the table is empty. The last good set of
lines is kept whenever a fetch fails or returns nothing.
"""
from __future__ import annotations

import csv
import io
import logging
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .models import SiteMetricLine

logger = logging.getLogger("twual.site_metrics")

MAX_LINES = 50
MAX_LINE_CHARS = 300
ON_DEMAND_COOLDOWN_SECONDS = 600
# Lines older than this are refreshed in the background after the response (the beat job also
# refreshes every 30 minutes), so a new line in the Sheet shows up within about half an hour.
STALE_AFTER = timedelta(minutes=30)
BACKGROUND_COOLDOWN_SECONDS = 300
_last_background_attempt: float = 0.0
_last_on_demand_attempt: float = 0.0
# Tests inject an httpx.MockTransport here; production leaves it None.
sheet_transport: httpx.AsyncBaseTransport | None = None


def site_metrics_url() -> str:
    settings = get_settings()
    return (
        f"https://docs.google.com/spreadsheets/d/{settings.google_sheets_spreadsheet_id}/gviz/tq"
        f"?tqx=out:csv&sheet={quote(settings.site_metrics_sheet_name, safe='')}&range={quote(settings.site_metrics_range, safe=':')}"
    )


def parse_metric_lines(text: str) -> list[str]:
    """First-column cells: stripped, non-empty, deduplicated (case-insensitive), capped."""
    lines: list[str] = []
    seen: set[str] = set()
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        value = " ".join(row[0].split())
        if not value or value.lower() in seen:
            continue
        seen.add(value.lower())
        lines.append(value[:MAX_LINE_CHARS])
        if len(lines) >= MAX_LINES:
            break
    return lines


async def fetch_metric_lines(client: httpx.AsyncClient | None = None) -> list[str]:
    owned = client is None
    http = client or httpx.AsyncClient(timeout=20.0, follow_redirects=True, transport=sheet_transport, headers={"User-Agent": "TwualBot/1.0 (+https://twual.com/trust)"})
    try:
        response = await http.get(site_metrics_url())
        response.raise_for_status()
        body = response.text
        # A private or missing sheet answers with an HTML sign-in page instead of CSV.
        if "text/html" in response.headers.get("content-type", "") or body.lstrip().startswith("<"):
            raise ValueError("Sheet did not return CSV (is it shared publicly?)")
        return parse_metric_lines(body)
    finally:
        if owned:
            await http.aclose()


async def refresh_site_metrics(db: AsyncSession, client: httpx.AsyncClient | None = None) -> list[str]:
    """Fetch and store the lines. Returns the new lines, or [] when the old rows were kept."""
    try:
        lines = await fetch_metric_lines(client)
    except Exception as exc:  # noqa: BLE001 - any failure keeps the last good lines
        logger.warning("site_metrics_fetch_failed: %s: %s", exc.__class__.__name__, exc)
        return []
    if not lines:
        logger.warning("site_metrics_empty: keeping the previous lines")
        return []
    fetched_at = datetime.now(timezone.utc)
    try:
        await db.execute(delete(SiteMetricLine))
        db.add_all(SiteMetricLine(position=index, text=line, fetched_at=fetched_at) for index, line in enumerate(lines))
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("site_metrics_store_failed")
        return []
    logger.info("site_metrics_refreshed: %d lines", len(lines))
    return lines


async def stored_lines(db: AsyncSession) -> tuple[list[str], datetime | None]:
    rows = list((await db.scalars(select(SiteMetricLine).order_by(SiteMetricLine.position))).all())
    fetched_at = rows[0].fetched_at if rows else None
    if fetched_at is not None and fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    return [row.text for row in rows], fetched_at


async def site_metrics(db: AsyncSession) -> dict:
    """Lines for GET /public/site-metrics. An empty table triggers at most one refresh per 10 minutes."""
    global _last_on_demand_attempt
    lines, fetched_at = await stored_lines(db)
    if lines:
        return {"lines": lines, "fetched_at": fetched_at, "source": "cache"}
    now = time.monotonic()
    if _last_on_demand_attempt and now - _last_on_demand_attempt < ON_DEMAND_COOLDOWN_SECONDS:
        return {"lines": [], "fetched_at": None, "source": "cache"}
    _last_on_demand_attempt = now
    if await refresh_site_metrics(db):
        lines, fetched_at = await stored_lines(db)
        return {"lines": lines, "fetched_at": fetched_at, "source": "sheet"}
    return {"lines": [], "fetched_at": None, "source": "cache"}


def is_stale(fetched_at: datetime | None) -> bool:
    return fetched_at is None or datetime.now(timezone.utc) - fetched_at > STALE_AFTER


async def refresh_if_due() -> None:
    """Background refresh after a request served stale lines; at most once per 5 minutes."""
    global _last_background_attempt
    now = time.monotonic()
    if _last_background_attempt and now - _last_background_attempt < BACKGROUND_COOLDOWN_SECONDS:
        return
    _last_background_attempt = now
    from .db import SessionLocal

    async with SessionLocal() as db:
        await refresh_site_metrics(db)


def reset_cooldown() -> None:
    """Test hook."""
    global _last_on_demand_attempt, _last_background_attempt
    _last_on_demand_attempt = 0.0
    _last_background_attempt = 0.0
