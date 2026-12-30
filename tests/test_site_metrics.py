"""Landing-page metrics lines from the Google Sheet (recorded fixture CSV, no network)."""
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app import site_metrics
from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import SiteMetricLine
from app.site_metrics import parse_metric_lines, refresh_site_metrics, site_metrics_url

# Recorded from gviz/tq?tqx=out:csv&sheet=Website%20Metrics&range=B23:B200 (trimmed).
FIXTURE_CSV = (
    '"$29.2 million in funding is open for applications right now"\n'
    '"1,385 opportunities are open right now"\n'
    '""\n'
    '"117 scholarships close this month"\n'
    '"  1,385 opportunities are open   right now "\n'
    '""\n'
)


def transport(status=200, body=FIXTURE_CSV, content_type="text/csv; charset=utf-8", fail=False):
    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            raise httpx.ConnectError("sheet down")
        handler.urls.append(str(request.url))
        return httpx.Response(status, text=body, headers={"content-type": content_type})
    handler.urls = []
    return httpx.MockTransport(handler), handler


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)
    site_metrics.reset_cooldown()


async def clear():
    async with SessionLocal() as db:
        await db.execute(delete(SiteMetricLine))
        await db.commit()


def test_parse_strips_dedupes_and_caps() -> None:
    assert parse_metric_lines(FIXTURE_CSV) == [
        "$29.2 million in funding is open for applications right now",
        "1,385 opportunities are open right now",
        "117 scholarships close this month",
    ]
    many = "\n".join(f'"Line {index} ' + "x" * 400 + '"' for index in range(80))
    parsed = parse_metric_lines(many)
    assert len(parsed) == 50 and all(len(line) <= 300 for line in parsed)


def test_url_encodes_sheet_name_and_range() -> None:
    url = site_metrics_url()
    assert "/gviz/tq?tqx=out:csv&sheet=Website%20Metrics&range=B23:B200" in url
    assert get_settings().google_sheets_spreadsheet_id in url


async def test_refresh_replaces_and_keeps_last_good_lines(monkeypatch) -> None:
    await clear()
    good, _ = transport()
    async with SessionLocal() as db:
        async with httpx.AsyncClient(transport=good) as client:
            assert len(await refresh_site_metrics(db, client)) == 3
        for bad in (transport(fail=True)[0], transport(status=500)[0], transport(body="<html>Sign in</html>", content_type="text/html")[0], transport(body='""\n""\n')[0]):
            async with httpx.AsyncClient(transport=bad) as client:
                assert await refresh_site_metrics(db, client) == []
        lines, fetched_at = await site_metrics.stored_lines(db)
    assert lines[0].startswith("$29.2 million") and len(lines) == 3 and fetched_at is not None


def test_endpoint_refreshes_once_when_empty_then_serves_cache(monkeypatch) -> None:
    with TestClient(app) as client:
        client.portal.call(clear)
        down, _ = transport(fail=True)
        monkeypatch.setattr(site_metrics, "sheet_transport", down)
        empty = client.get("/api/v1/public/site-metrics")
        assert empty.status_code == 200 and empty.json() == {"lines": [], "fetched_at": None, "source": "cache"}
        good, handler = transport()
        monkeypatch.setattr(site_metrics, "sheet_transport", good)
        # Cooldown: a second empty-table request within 10 minutes does not hit the sheet again.
        assert client.get("/api/v1/public/site-metrics").json()["lines"] == []
        assert handler.urls == []
        site_metrics.reset_cooldown()
        fresh = client.get("/api/v1/public/site-metrics")
        assert fresh.json()["source"] == "sheet" and len(fresh.json()["lines"]) == 3
        assert fresh.headers["cache-control"] == "public, max-age=300, stale-while-revalidate=3600"
        cached = client.get("/api/v1/public/site-metrics").json()
        assert cached["source"] == "cache" and cached["fetched_at"] and len(handler.urls) == 1



def test_stale_lines_refresh_in_the_background(monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    from app.models import SiteMetricLine

    with TestClient(app) as client:
        client.portal.call(clear)
        site_metrics.reset_cooldown()
        good, handler = transport()
        monkeypatch.setattr(site_metrics, "sheet_transport", good)
        assert len(client.get("/api/v1/public/site-metrics").json()["lines"]) == 3  # first fill
        calls = len(handler.urls)
        client.get("/api/v1/public/site-metrics")
        assert len(handler.urls) == calls  # fresh lines: no refetch

        async def age(db):
            await db.execute(update(SiteMetricLine).values(fetched_at=datetime.now(timezone.utc) - timedelta(hours=2)))
        from tests.helpers_runner import run_db
        run_db(client, age)
        stale = client.get("/api/v1/public/site-metrics")
        assert stale.json()["source"] == "cache" and len(stale.json()["lines"]) == 3  # served at once
        assert len(handler.urls) == calls + 1  # and refreshed after the response
        client.get("/api/v1/public/site-metrics")
        assert len(handler.urls) == calls + 1  # cooldown: not again straight away
