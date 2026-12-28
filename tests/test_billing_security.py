"""Exploit-focused tests for the Paystack -> Twual Pro projection."""

import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import billing
from app.billing import (
    add_interval,
    apply_provider_event,
    reprocess_unprocessed_events,
    verification_event,
    webhook_event_id,
)
from app.config import get_settings
from app.db import Base
from app.main import app
from app.models import (
    BillingCheckoutSession,
    BillingPayment,
    Entitlement,
    PaymentEvent,
    Subscription,
    User,
)
from app.quota import is_pro

PLAN = "PLN_twualpro_test"


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    """These tests make many requests from one client IP; rate limiting is tested elsewhere."""
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


@pytest.fixture
def plan_code(monkeypatch):
    monkeypatch.setattr(get_settings(), "paystack_pro_plan_code", PLAN)
    return PLAN


@pytest.fixture
async def session():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        yield db
    await engine.dispose()


async def make_user(db, email: str | None = None) -> User:
    user = User(email=email or f"pay-{uuid4()}@example.com", full_name="Paying Runner", role="runner", email_verified=True)
    db.add(user)
    await db.commit()
    return user


async def make_checkout(db, user: User, amount: int = 99900) -> BillingCheckoutSession:
    checkout = BillingCheckoutSession(user_id=user.id, plan_code="twual_pro", reference=f"twual_{uuid4().hex}", amount=amount, currency="NGN", status="pending")
    db.add(checkout)
    await db.commit()
    return checkout


def charge(reference: str, *, amount: int = 99900, currency: str = "NGN", **extra) -> dict:
    data = {"id": int(uuid4().int % 10**9), "reference": reference, "status": "success", "amount": amount, "currency": currency, "paid_at": "2026-12-01T10:00:00Z", "customer": {"email": "someone@example.com", "customer_code": f"CUS_{uuid4().hex[:10]}"}}
    data.update(extra)
    return {"event": "charge.success", "data": data}


async def test_metadata_alone_never_grants_pro(session) -> None:
    victim_beneficiary = await make_user(session)
    payload = charge(f"inline_{uuid4().hex}", amount=100, metadata={"user_id": victim_beneficiary.id})
    assert await apply_provider_event(session, "charge.success", payload) == "ignored_unmatched"
    await session.commit()
    assert not await is_pro(session, victim_beneficiary)


async def test_underpaid_checkout_is_rejected(session) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user)
    outcome = await apply_provider_event(session, "charge.success", charge(checkout.reference, amount=100))
    await session.commit()
    assert outcome == "ignored_amount"
    assert not await is_pro(session, user)
    payment = await session.scalar(select(BillingPayment).where(BillingPayment.reference == checkout.reference))
    assert payment.status == "rejected"


async def test_wrong_currency_is_rejected(session) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user)
    assert await apply_provider_event(session, "charge.success", charge(checkout.reference, currency="USD")) == "ignored_amount"
    await session.commit()
    assert not await is_pro(session, user)


async def test_plan_code_payment_below_price_is_rejected(session, plan_code) -> None:
    user = await make_user(session)
    payload = charge(f"tx_{uuid4().hex}", amount=50000, plan={"plan_code": plan_code, "interval": "monthly"}, metadata={"user_id": user.id})
    assert await apply_provider_event(session, "charge.success", payload) == "ignored_amount"


async def test_valid_checkout_grants_pro_with_period_from_interval(session) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user)
    assert await apply_provider_event(session, "charge.success", charge(checkout.reference)) == "granted"
    await session.commit()
    assert await is_pro(session, user)
    subscription = await session.scalar(select(Subscription).where(Subscription.user_id == user.id))
    period_end = subscription.current_period_end.replace(tzinfo=timezone.utc) if subscription.current_period_end.tzinfo is None else subscription.current_period_end
    assert period_end == datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)  # paid_at + 1 month, never paid_at
    assert subscription.plan_code == "twual_pro"
    entitlement = await session.scalar(select(Entitlement).where(Entitlement.user_id == user.id))
    assert entitlement.code == "twual_pro"


async def test_next_payment_date_wins_over_interval(session) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user)
    await apply_provider_event(session, "charge.success", charge(checkout.reference, next_payment_date="2027-01-05T00:00:00Z"))
    await session.commit()
    subscription = await session.scalar(select(Subscription).where(Subscription.user_id == user.id))
    assert subscription.current_period_end.replace(tzinfo=timezone.utc).date().isoformat() == "2027-01-05"


async def test_renewal_without_metadata_resolves_by_customer_code(session, plan_code) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user)
    first = charge(checkout.reference)
    customer_code = first["data"]["customer"]["customer_code"]
    await apply_provider_event(session, "charge.success", first)
    await session.commit()
    renewal = charge(f"renew_{uuid4().hex}", paid_at="2027-01-01T10:00:00Z", plan={"plan_code": plan_code, "interval": "monthly"}, customer={"customer_code": customer_code, "email": "other@example.com"})
    assert await apply_provider_event(session, "charge.success", renewal) == "granted"
    await session.commit()
    subscriptions = (await session.scalars(select(Subscription).where(Subscription.user_id == user.id))).all()
    assert len(subscriptions) == 1
    assert subscriptions[0].current_period_end.replace(tzinfo=timezone.utc).date().isoformat() == "2027-02-01"


async def test_subscription_create_resolves_by_email_and_disable_by_code(session, plan_code) -> None:
    user = await make_user(session, f"Sub-{uuid4()}@Example.com")
    code = f"SUB_{uuid4().hex[:10]}"
    future = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
    created = {"event": "subscription.create", "data": {"id": 9, "subscription_code": code, "status": "active", "amount": 99900, "next_payment_date": future, "plan": {"plan_code": plan_code, "interval": "monthly", "currency": "NGN", "amount": 99900}, "customer": {"email": user.email.lower(), "customer_code": "CUS_mail"}}}
    assert await apply_provider_event(session, "subscription.create", created) == "granted"
    await session.commit()
    assert await is_pro(session, user)
    disabled = {"event": "subscription.disable", "data": {"subscription_code": code, "status": "complete"}}
    assert await apply_provider_event(session, "subscription.disable", disabled) == "cancelled"
    await session.commit()
    assert await is_pro(session, user)  # paid time is kept until the period ends
    subscription = await session.scalar(select(Subscription).where(Subscription.provider_subscription_ref == code))
    assert subscription.status == "cancelled"
    subscription.current_period_end = datetime.now(timezone.utc) - timedelta(days=1)
    await session.commit()
    await apply_provider_event(session, "subscription.disable", disabled)
    await session.commit()
    assert not await is_pro(session, user)


async def test_unknown_subscription_code_does_not_grant(session) -> None:
    payload = {"event": "subscription.create", "data": {"subscription_code": "SUB_unknown", "amount": 99900, "plan": {"plan_code": "PLN_someone_else", "currency": "NGN"}, "customer": {"email": f"nobody-{uuid4()}@example.com"}}}
    assert await apply_provider_event(session, "subscription.create", payload) == "ignored_unknown_user"


async def test_payment_reference_is_not_duplicated(session) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user)
    payload = charge(checkout.reference)
    await apply_provider_event(session, "charge.success", payload)
    await session.commit()
    await apply_provider_event(session, "charge.success", payload)
    await session.commit()
    count = await session.scalar(select(func.count(BillingPayment.id)).where(BillingPayment.reference == checkout.reference))
    assert count == 1


async def test_concurrent_payment_insert_is_tolerated(session, monkeypatch) -> None:
    user = await make_user(session)
    reference = f"race_{uuid4().hex}"
    session.add(BillingPayment(user_id=user.id, reference=reference, amount=99900, currency="NGN", status="pending"))
    await session.commit()
    real_scalar = session.scalar
    calls = {"n": 0}

    async def stale_first_lookup(statement, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # simulate the row not being visible yet (another worker inserted it)
        return await real_scalar(statement, *args, **kwargs)

    monkeypatch.setattr(session, "scalar", stale_first_lookup)
    payment = await billing._upsert_payment(session, reference=reference, values={"user_id": user.id, "amount": 99900, "currency": "NGN", "status": "success"})
    monkeypatch.setattr(session, "scalar", real_scalar)
    await session.commit()
    assert payment.status == "success"
    assert await session.scalar(select(func.count(BillingPayment.id)).where(BillingPayment.reference == reference)) == 1


def test_verify_maps_only_final_statuses() -> None:
    assert verification_event({"status": "success"}) == ("charge.success", "success")
    assert verification_event({"status": "failed"}) == ("charge.failed", "failed")
    for status in ("abandoned", "ongoing", "pending", "reversed", None):
        assert verification_event({"status": status})[0] is None


def test_webhook_id_comes_from_signed_body() -> None:
    body = json.dumps({"event": "charge.success", "data": {"id": 42, "reference": "r", "status": "success"}}).encode()
    assert webhook_event_id(json.loads(body), body) == "charge.success:42:success"
    bare = json.dumps({"event": "subscription.not_renew", "data": {}}).encode()
    assert webhook_event_id(json.loads(bare), bare).startswith("subscription.not_renew:sha256:")


def test_add_interval_clamps_month_end() -> None:
    assert add_interval(datetime(2027, 1, 31, tzinfo=timezone.utc), "monthly") == datetime(2027, 2, 28, tzinfo=timezone.utc)
    assert add_interval(datetime(2027, 1, 31, tzinfo=timezone.utc), "annually") == datetime(2028, 1, 31, tzinfo=timezone.utc)


def _signed(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()


def test_webhook_ignores_unsigned_event_id_header(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "paystack_secret_key", "whsec-test")
    monkeypatch.setattr(settings, "billing_webhook_processing_enabled", False)
    body = json.dumps({"event": "charge.success", "data": {"id": int(uuid4().int % 10**9), "reference": f"wh_{uuid4().hex}", "status": "success"}}).encode()
    with TestClient(app) as client:
        for header in ("evt-1", "evt-2", "evt-3"):
            response = client.post("/api/v1/billing/paystack/webhook", content=body, headers={"x-paystack-signature": _signed(body, "whsec-test"), "x-paystack-event-id": header})
            assert response.status_code == 202
        bad = client.post("/api/v1/billing/paystack/webhook", content=body, headers={"x-paystack-signature": "nope"})
        assert bad.status_code == 401
    expected = webhook_event_id(json.loads(body), body)

    import asyncio

    async def count() -> int:
        engine = create_async_engine(os.environ["DATABASE_URL"])
        async with engine.connect() as connection:
            value = await connection.scalar(select(func.count(PaymentEvent.id)).where(PaymentEvent.provider_event_id == expected))
        await engine.dispose()
        return int(value or 0)

    assert asyncio.run(count()) == 1


async def test_sweep_reprocesses_unprocessed_events(session) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user)
    payload = charge(checkout.reference)
    event = PaymentEvent(provider_event_id=f"charge.success:{uuid4()}", event_type="charge.success", payload=payload, processed=False)
    broken = PaymentEvent(provider_event_id=f"bad:{uuid4()}", event_type="charge.success", payload={"data": {"reference": checkout.reference, "amount": "not-a-number"}}, processed=False)
    session.add_all([event, broken])
    await session.commit()
    result = await reprocess_unprocessed_events(session, older_than_seconds=0)
    assert result["processed"] >= 1
    await session.refresh(event)
    assert event.processed is True
    assert await is_pro(session, user)


def _register(client: TestClient) -> tuple[str, str]:
    response = client.post("/api/v1/auth/register", json={"email": f"checkout-{uuid4()}@example.com", "full_name": "Checkout Runner", "password": "password123", "accept_terms": True})
    token = response.json()["access_token"]
    me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
    return token, me["id"]


def test_checkout_refused_when_pro_active_and_expired_pro_is_free() -> None:
    import asyncio

    async def grant(user_id: str, expires_at: datetime) -> None:
        engine = create_async_engine(os.environ["DATABASE_URL"])
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as db:
            db.add(Entitlement(user_id=user_id, code="twual_plus", status="active", expires_at=expires_at))
            await db.commit()
        await engine.dispose()

    with TestClient(app) as client:
        token, user_id = _register(client)
        asyncio.run(grant(user_id, datetime.now(timezone.utc) + timedelta(days=5)))
        headers = {"Authorization": f"Bearer {token}"}
        refused = client.post("/api/v1/billing/checkout", json={"plan_code": "twual_pro"}, headers=headers)
        assert refused.status_code == 409
        summary = client.get("/api/v1/billing/summary", headers=headers).json()
        assert summary["entitlement_active"] is True and summary["current_plan"]["code"] == "twual_pro"
        assert client.get("/api/v1/me/quota", headers=headers).json()["plan"] == "pro"

        token2, user2 = _register(client)
        asyncio.run(grant(user2, datetime.now(timezone.utc) - timedelta(days=1)))
        headers2 = {"Authorization": f"Bearer {token2}"}
        summary2 = client.get("/api/v1/billing/summary", headers=headers2).json()
        assert summary2["entitlement_active"] is False and summary2["current_plan"]["code"] == "twual_free"
        assert client.get("/api/v1/billing/entitlements", headers=headers2).json() == []
