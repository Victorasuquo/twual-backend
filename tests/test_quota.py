"""Daily free quota: 5 distinct opportunities per Africa/Lagos day, Pro unlimited."""

import os
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import quota
from app.config import get_settings
from app.db import Base
from app.main import app
from app.models import Entitlement, Opportunity, OpportunityView, User
from app.quota import LAGOS, admit, is_pro, lagos_today, next_reset, quota_status


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    """These tests make many requests from one client IP; rate limiting is tested elsewhere."""
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


@pytest.fixture
async def session():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        yield db
    await engine.dispose()


async def make_user(db) -> User:
    user = User(email=f"quota-{uuid4()}@example.com", full_name="Quota Runner", role="runner", email_verified=True)
    db.add(user)
    await db.commit()
    return user


async def make_opportunities(db, count: int) -> list[str]:
    items = [Opportunity(title=f"Scholarship {uuid4()}", summary="A fully funded scholarship for Runners.", category="Scholarship", application_url="https://example.org/apply", source_url="https://example.org", status="published") for _ in range(count)]
    db.add_all(items)
    await db.commit()
    return [item.id for item in items]


async def test_free_user_gets_five_distinct_and_sixth_is_locked(session) -> None:
    user = await make_user(session)
    ids = await make_opportunities(session, 8)
    first = await admit(session, user, ids[:3], "line")
    assert first == set(ids[:3])
    second = await admit(session, user, ids[3:8], "detail")
    assert second == set(ids[3:5])  # only two slots left
    status = await quota_status(session, user)
    assert (status.plan, status.limit, status.used, status.remaining) == ("free", 5, 5, 0)
    assert await admit(session, user, [ids[6]], "line") == set()


async def test_reviewing_todays_opportunities_is_always_free(session) -> None:
    user = await make_user(session)
    ids = await make_opportunities(session, 6)
    await admit(session, user, ids[:5], "line")
    assert await admit(session, user, [ids[0], ids[4], ids[5]], "line") == {ids[0], ids[4]}
    again = await admit(session, user, ids[:5], "detail")
    assert again == set(ids[:5])
    rows = await session.scalar(select(func.count(OpportunityView.id)).where(OpportunityView.user_id == user.id))
    assert rows == 5  # idempotent: no duplicate view rows


async def test_unknown_ids_never_consume_quota(session) -> None:
    user = await make_user(session)
    assert await admit(session, user, [str(uuid4()), str(uuid4())], "line") == set()
    assert (await quota_status(session, user)).used == 0


async def test_pro_is_unlimited_and_still_records_views(session) -> None:
    user = await make_user(session)
    session.add(Entitlement(user_id=user.id, code="twual_pro", status="active", expires_at=datetime.now(timezone.utc) + timedelta(days=10)))
    await session.commit()
    ids = await make_opportunities(session, 9)
    assert await is_pro(session, user)
    assert await admit(session, user, ids, "line") == set(ids)
    status = await quota_status(session, user)
    assert (status.plan, status.limit, status.remaining, status.used) == ("pro", None, None, 9)


async def test_legacy_plus_counts_but_expired_entitlement_does_not(session) -> None:
    legacy = await make_user(session)
    session.add(Entitlement(user_id=legacy.id, code="twual_plus", status="active", expires_at=None))
    expired = await make_user(session)
    session.add(Entitlement(user_id=expired.id, code="twual_pro", status="active", expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
    inactive = await make_user(session)
    session.add(Entitlement(user_id=inactive.id, code="twual_pro", status="inactive", expires_at=None))
    await session.commit()
    assert await is_pro(session, legacy)
    assert not await is_pro(session, expired)
    assert not await is_pro(session, inactive)
    assert (await quota_status(session, expired)).plan == "free"


async def test_quota_resets_at_lagos_midnight(session, monkeypatch) -> None:
    user = await make_user(session)
    ids = await make_opportunities(session, 7)
    await admit(session, user, ids[:5], "line")
    assert await admit(session, user, [ids[5]], "line") == set()
    tomorrow = lagos_today() + timedelta(days=1)
    monkeypatch.setattr(quota, "lagos_today", lambda now=None: tomorrow)
    assert await admit(session, user, [ids[5], ids[6]], "line") == {ids[5], ids[6]}
    assert (await quota_status(session, user)).used == 2


def test_lagos_day_boundaries() -> None:
    # 23:30 UTC is already 00:30 the next day in Lagos (UTC+1).
    late_utc = datetime(2026, 3, 1, 23, 30, tzinfo=timezone.utc)
    assert lagos_today(late_utc) == date(2026, 3, 2)
    assert next_reset(late_utc) == datetime(2026, 3, 3, tzinfo=LAGOS)
    before_midnight = datetime(2026, 3, 1, 23, 59, tzinfo=LAGOS)
    assert next_reset(before_midnight) == datetime(2026, 3, 2, tzinfo=LAGOS)


def test_me_quota_endpoint() -> None:
    with TestClient(app) as client:
        response = client.post("/api/v1/auth/register", json={"email": f"quota-api-{uuid4()}@example.com", "full_name": "Quota Api", "password": "password123", "accept_terms": True})
        token = response.json()["access_token"]
        assert client.get("/api/v1/me/quota").status_code == 401
        body = client.get("/api/v1/me/quota", headers={"Authorization": f"Bearer {token}"}).json()
        assert body["plan"] == "free" and body["limit"] == 5 and body["used"] == 0 and body["remaining"] == 5
        assert datetime.fromisoformat(body["resets_at"]) > datetime.now(timezone.utc)
