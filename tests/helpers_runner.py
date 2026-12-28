"""Shared fixtures-as-functions for the Runner tests (feed, quota, CV)."""

from __future__ import annotations

import inspect
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app import quota
from app.config import get_settings
from app.db import SessionLocal
from app.models import Entitlement, Opportunity, OpportunityView, Organisation, User

FREE_LIMIT = 5


@pytest.fixture(autouse=True)
def relaxed_rate_limits(monkeypatch):
    """These tests make many requests from one client; rate limiting has its own tests."""
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    if hasattr(settings, "auth_rate_limit_per_minute"):
        monkeypatch.setattr(settings, "auth_rate_limit_per_minute", 10_000)


def quota_is_stub() -> bool:
    return "Phase-0 stub" in inspect.getsource(quota.admit)


async def _reference_is_pro(db, user: User) -> bool:
    now = datetime.now(timezone.utc)
    rows = (await db.scalars(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.code == "twual_pro", Entitlement.status == "active"))).all()
    return any(row.expires_at is None or (row.expires_at.replace(tzinfo=timezone.utc) if row.expires_at.tzinfo is None else row.expires_at) > now for row in rows)


async def _reference_admit(db, user: User, opportunity_ids: list[str], source: str) -> set[str]:
    """Reference implementation of the C contract, used only while app.quota is still the stub."""
    today = datetime.now(quota.LAGOS).date()
    seen = set((await db.scalars(select(OpportunityView.opportunity_id).where(OpportunityView.user_id == user.id, OpportunityView.view_date == today))).all())
    pro = await _reference_is_pro(db, user)
    admitted: set[str] = set()
    for opportunity_id in dict.fromkeys(opportunity_ids):
        if opportunity_id in seen:
            admitted.add(opportunity_id)
        elif pro or len(seen) < FREE_LIMIT:
            db.add(OpportunityView(user_id=user.id, opportunity_id=opportunity_id, view_date=today, source=source))
            seen.add(opportunity_id)
            admitted.add(opportunity_id)
    await db.flush()
    return admitted


async def _reference_status(db, user: User) -> quota.QuotaStatus:
    today = datetime.now(quota.LAGOS).date()
    used = await db.scalar(select(func.count()).select_from(OpportunityView).where(OpportunityView.user_id == user.id, OpportunityView.view_date == today)) or 0
    if await _reference_is_pro(db, user):
        return quota.QuotaStatus(plan="pro", limit=None, used=used, remaining=None, resets_at=quota.next_reset().isoformat())
    return quota.QuotaStatus(plan="free", limit=FREE_LIMIT, used=used, remaining=max(0, FREE_LIMIT - used), resets_at=quota.next_reset().isoformat())


def install_quota(monkeypatch) -> None:
    """Use workstream C's quota when it has landed; otherwise the contract's reference behaviour."""
    if quota_is_stub():
        monkeypatch.setattr(quota, "admit", _reference_admit)
        monkeypatch.setattr(quota, "quota_status", _reference_status)
        monkeypatch.setattr(quota, "is_pro", _reference_is_pro)


def register(client, name: str = "Test Runner") -> tuple[dict, str]:
    email = f"runner-{uuid4()}@example.com"
    response = client.post("/api/v1/auth/register", json={"email": email, "full_name": name, "password": "password123", "accept_terms": True})
    assert response.status_code == 201, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    me = client.get("/api/v1/me", headers=headers)
    return headers, me.json()["id"]


async def _seed(rows: list[dict], organisation: dict | None) -> list[str]:
    async with SessionLocal() as db:
        org_id = None
        if organisation:
            org = Organisation(name=organisation.get("name", "Seed Org"), organisation_type="ngo", slug=organisation.get("slug", f"org-{uuid4().hex[:8]}"), verified=organisation.get("verified", True), status=organisation.get("status", "active"), logo_key=organisation.get("logo_key"))
            db.add(org)
            await db.flush()
            org_id = org.id
        ids = []
        for row in rows:
            item = Opportunity(
                organisation_id=row.pop("organisation_id", org_id),
                title=row.pop("title"),
                summary=row.pop("summary", "A real opportunity summary for testing the Line."),
                category=row.pop("category", "Fellowship"),
                location=row.pop("location", "Nigeria"),
                application_url="https://example.com/apply",
                source_url=f"https://example.com/{uuid4()}",
                deadline=row.pop("deadline", datetime.now(timezone.utc) + timedelta(days=30)),
                status=row.pop("status", "published"),
                eligibility=row.pop("eligibility", {}),
                fit_metadata=row.pop("fit_metadata", {}),
                published_at=datetime.now(timezone.utc),
                **row,
            )
            db.add(item)
            await db.flush()
            ids.append(item.id)
        await db.commit()
        return ids


def seed(client, rows: list[dict], organisation: dict | None = None) -> list[str]:
    return client.portal.call(_seed, rows, organisation)


async def _run(statement_fn):
    async with SessionLocal() as db:
        result = await statement_fn(db)
        await db.commit()
        return result


def run_db(client, fn):
    """Run `await fn(db)` on the app's event loop and commit."""
    return client.portal.call(_run, fn)


def add_views(client, user_id: str, opportunity_ids: list[str], day: date) -> None:
    async def insert(db):
        for opportunity_id in opportunity_ids:
            db.add(OpportunityView(user_id=user_id, opportunity_id=opportunity_id, view_date=day, source="line"))
    run_db(client, insert)


def make_pro(client, user_id: str) -> None:
    async def insert(db):
        db.add(Entitlement(user_id=user_id, code="twual_pro", status="active", source="paystack", expires_at=datetime.now(timezone.utc) + timedelta(days=30)))
    run_db(client, insert)
