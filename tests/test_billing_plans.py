"""Twual Pro catalogue: monthly/yearly x NGN/USD prices, the coming-soon AI plan, and grants."""

import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.billing import apply_provider_event
from app.config import get_settings
from app.db import Base
from app.main import app
from app.models import BillingCheckoutSession, Subscription, User
from app.providers import PaystackProvider
from app.quota import is_pro

CODES = {
    "paystack_pro_plan_code": "PLN_ngn_month",
    "paystack_pro_yearly_plan_code": "PLN_ngn_year",
    "paystack_pro_usd_plan_code": "PLN_usd_month",
    "paystack_pro_usd_yearly_plan_code": "PLN_usd_year",
}


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


@pytest.fixture
def all_codes(monkeypatch):
    for name, value in CODES.items():
        monkeypatch.setattr(get_settings(), name, value)
    return CODES


@pytest.fixture
def ngn_only(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "paystack_pro_plan_code", CODES["paystack_pro_plan_code"])
    monkeypatch.setattr(settings, "paystack_pro_yearly_plan_code", CODES["paystack_pro_yearly_plan_code"])
    monkeypatch.setattr(settings, "paystack_pro_usd_plan_code", "")
    monkeypatch.setattr(settings, "paystack_pro_usd_yearly_plan_code", "")


@pytest.fixture
def fake_paystack(monkeypatch):
    """Record initialize calls instead of calling Paystack."""
    calls: list[dict] = []

    async def initialize(self, **kwargs):
        calls.append(kwargs)
        return {"authorization_url": f"https://checkout.paystack.test/{kwargs['reference']}", "reference": kwargs["reference"]}

    monkeypatch.setattr(PaystackProvider, "initialize_transaction", initialize)
    return calls


@pytest.fixture
async def session():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        yield db
    await engine.dispose()


def _register(client: TestClient) -> dict:
    response = client.post("/api/v1/auth/register", json={"email": f"plans-{uuid4()}@example.com", "full_name": "Plan Runner", "password": "password123", "accept_terms": True})
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_plans_list_catalogue_and_coming_soon_ai(all_codes) -> None:
    with TestClient(app) as client:
        plans = {plan["code"]: plan for plan in client.get("/api/v1/billing/plans").json()}
    assert list(plans) == ["twual_free", "twual_pro", "twual_pro_ai"]
    prices = {(row["interval"], row["currency"]): row for row in plans["twual_pro"]["prices"]}
    assert prices[("month", "NGN")]["amount_minor"] == 99900 and prices[("month", "NGN")]["display_amount"] == "₦999"
    assert prices[("year", "NGN")]["amount_minor"] == 1138900 and prices[("year", "NGN")]["display_amount"] == "₦11,389"
    assert prices[("year", "NGN")]["savings_percent"] == 5 and prices[("year", "NGN")]["monthly_equivalent_display"] == "₦949.08"
    assert prices[("month", "USD")]["amount_minor"] == 99 and prices[("month", "USD")]["display_amount"] == "$0.99"
    assert prices[("year", "USD")]["amount_minor"] == 1129 and prices[("year", "USD")]["savings_percent"] == 5
    assert all(row["available"] for row in prices.values())
    assert plans["twual_pro"]["price_minor"] == 99900 and plans["twual_pro"]["currency"] == "NGN"  # legacy fields
    ai = plans["twual_pro_ai"]
    assert ai["available"] is False and ai["coming_soon"] is True
    assert ai["prices"] == [{**ai["prices"][0], "currency": "USD", "amount_minor": 500, "available": False}]
    assert ai["features"][0] == "Everything in Twual Pro"


def test_usd_unavailable_without_plan_codes(ngn_only) -> None:
    with TestClient(app) as client:
        plans = {plan["code"]: plan for plan in client.get("/api/v1/billing/plans").json()}
    available = {(row["interval"], row["currency"]): row["available"] for row in plans["twual_pro"]["prices"]}
    assert available == {("month", "NGN"): True, ("year", "NGN"): True, ("month", "USD"): False, ("year", "USD"): False}


@pytest.mark.parametrize(
    ("interval", "currency", "amount", "code"),
    [("month", "NGN", 99900, "PLN_ngn_month"), ("year", "NGN", 1138900, "PLN_ngn_year"), ("month", "USD", 99, "PLN_usd_month"), ("year", "USD", 1129, "PLN_usd_year")],
)
def test_checkout_for_each_price(all_codes, fake_paystack, interval, currency, amount, code) -> None:
    with TestClient(app) as client:
        headers = _register(client)
        response = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": interval, "currency": currency}, headers=headers)
        assert response.status_code == 200, response.text
        reference = response.json()["reference"]
        status = client.get(f"/api/v1/billing/checkout/{reference}", headers=headers).json()
    assert fake_paystack[-1]["amount"] == amount and fake_paystack[-1]["currency"] == currency and fake_paystack[-1]["plan_code"] == code
    assert (status["billing_interval"], status["currency"], status["amount"]) == (interval, currency, amount)


def test_switching_price_starts_a_new_checkout(all_codes, fake_paystack) -> None:
    with TestClient(app) as client:
        headers = _register(client)
        first = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": "month", "currency": "NGN"}, headers=headers).json()
        again = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": "month", "currency": "NGN"}, headers=headers).json()
        yearly = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": "year", "currency": "NGN"}, headers=headers).json()
    assert first["reference"] == again["reference"]
    assert yearly["reference"] != first["reference"]
    assert len(fake_paystack) == 2


def test_legacy_checkout_shape_is_monthly_ngn(all_codes, fake_paystack) -> None:
    with TestClient(app) as client:
        headers = _register(client)
        response = client.post("/api/v1/billing/checkout", json={"plan_code": "twual_pro"}, headers=headers)
    assert response.status_code == 200
    assert fake_paystack[-1]["amount"] == 99900 and fake_paystack[-1]["currency"] == "NGN"


def test_unavailable_usd_and_ai_plan_are_rejected(ngn_only, fake_paystack) -> None:
    with TestClient(app) as client:
        headers = _register(client)
        usd = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": "month", "currency": "USD"}, headers=headers)
        assert usd.status_code == 409
        ai = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro_ai", "interval": "month", "currency": "USD"}, headers=headers)
        assert ai.status_code == 409 and "coming soon" in ai.json()["detail"]
        bad = client.post("/api/v1/billing/checkout", json={"plan": "twual_gold", "interval": "month", "currency": "NGN"}, headers=headers)
        assert bad.status_code == 422
        bad_currency = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "currency": "EUR"}, headers=headers)
        assert bad_currency.status_code == 422
    assert fake_paystack == []


async def make_user(db) -> User:
    user = User(email=f"plans-{uuid4()}@example.com", full_name="Plan Runner", role="runner", email_verified=True)
    db.add(user)
    await db.commit()
    return user


async def make_checkout(db, user: User, *, interval: str, currency: str, amount: int) -> BillingCheckoutSession:
    checkout = BillingCheckoutSession(user_id=user.id, plan_code="twual_pro", reference=f"twual_{uuid4().hex}", amount=amount, currency=currency, billing_interval=interval, status="pending")
    db.add(checkout)
    await db.commit()
    return checkout


def charge(reference: str, *, amount: int, currency: str, **extra) -> dict:
    data = {"id": int(uuid4().int % 10**9), "reference": reference, "status": "success", "amount": amount, "currency": currency, "paid_at": "2026-12-01T10:00:00Z", "customer": {"email": "someone@example.com", "customer_code": f"CUS_{uuid4().hex[:10]}"}}
    data.update(extra)
    return {"event": "charge.success", "data": data}


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def test_yearly_checkout_grants_twelve_months(session, all_codes) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user, interval="year", currency="NGN", amount=1138900)
    # A monthly interval in the payload is ignored: the period comes from the price.
    assert await apply_provider_event(session, "charge.success", charge(checkout.reference, amount=1138900, currency="NGN", plan={"interval": "monthly"})) == "granted"
    await session.commit()
    assert await is_pro(session, user)
    subscription = await session.scalar(select(Subscription).where(Subscription.user_id == user.id))
    assert _utc(subscription.current_period_end) == datetime(2027, 12, 1, 10, 0, tzinfo=timezone.utc)
    assert (subscription.billing_interval, subscription.currency) == ("year", "NGN")


async def test_yearly_checkout_paid_at_monthly_price_is_rejected(session, all_codes) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user, interval="year", currency="NGN", amount=1138900)
    assert await apply_provider_event(session, "charge.success", charge(checkout.reference, amount=99900, currency="NGN")) == "ignored_amount"
    await session.commit()
    assert not await is_pro(session, user)


async def test_usd_checkout_grants_and_rejects_wrong_currency_or_short_amount(session, all_codes) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user, interval="month", currency="USD", amount=99)
    assert await apply_provider_event(session, "charge.success", charge(checkout.reference, amount=99, currency="NGN")) == "ignored_amount"
    assert await apply_provider_event(session, "charge.success", charge(checkout.reference, amount=98, currency="USD")) == "ignored_amount"
    await session.commit()
    assert not await is_pro(session, user)
    assert await apply_provider_event(session, "charge.success", charge(checkout.reference, amount=99, currency="USD")) == "granted"
    await session.commit()
    assert await is_pro(session, user)


async def test_usd_plan_code_event_without_checkout_needs_usd_price(session, all_codes) -> None:
    user = await make_user(session)
    ngn_paid = charge(f"tx_{uuid4().hex}", amount=1129, currency="NGN", plan={"plan_code": "PLN_usd_year"}, metadata={"user_id": user.id})
    assert await apply_provider_event(session, "charge.success", ngn_paid) == "ignored_amount"
    short = charge(f"tx_{uuid4().hex}", amount=99, currency="USD", plan={"plan_code": "PLN_usd_year"}, metadata={"user_id": user.id})
    assert await apply_provider_event(session, "charge.success", short) == "ignored_amount"
    await session.commit()
    assert not await is_pro(session, user)


async def test_yearly_renewal_by_plan_code_extends_a_year(session, all_codes) -> None:
    user = await make_user(session)
    checkout = await make_checkout(session, user, interval="year", currency="USD", amount=1129)
    first = charge(checkout.reference, amount=1129, currency="USD")
    customer_code = first["data"]["customer"]["customer_code"]
    assert await apply_provider_event(session, "charge.success", first) == "granted"
    await session.commit()
    renewal = charge(f"renew_{uuid4().hex}", amount=1129, currency="USD", paid_at="2027-12-01T10:00:00Z", plan={"plan_code": "PLN_usd_year", "interval": "annually"}, customer={"customer_code": customer_code, "email": "other@example.com"})
    assert await apply_provider_event(session, "charge.success", renewal) == "granted"
    await session.commit()
    subscriptions = (await session.scalars(select(Subscription).where(Subscription.user_id == user.id))).all()
    assert len(subscriptions) == 1
    assert _utc(subscriptions[0].current_period_end) == datetime(2028, 12, 1, 10, 0, tzinfo=timezone.utc)


async def test_known_yearly_subscription_renewal_without_plan_needs_yearly_amount(session, all_codes) -> None:
    user = await make_user(session)
    code = f"SUB_{uuid4().hex[:10]}"
    session.add(Subscription(user_id=user.id, plan_code="twual_pro", status="active", provider_subscription_ref=code, billing_interval="year", currency="NGN"))
    await session.commit()
    monthly_amount = charge(f"inv_{uuid4().hex}", amount=99900, currency="NGN", subscription={"subscription_code": code})
    assert await apply_provider_event(session, "charge.success", monthly_amount) == "ignored_amount"
    yearly_amount = charge(f"inv_{uuid4().hex}", amount=1138900, currency="NGN", subscription={"subscription_code": code})
    assert await apply_provider_event(session, "charge.success", yearly_amount) == "granted"
    await session.commit()
    assert await is_pro(session, user)
