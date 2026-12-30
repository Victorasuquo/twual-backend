"""Flutterwave alongside Paystack: checkout, failover, API-verified webhooks, renewals, cancel.

Flutterwave is never called: FlutterwaveProvider methods are replaced by FakeFlutterwave, and
the HTTP layer is exercised separately with httpx.MockTransport.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.billing import apply_provider_event, reprocess_unprocessed_events
from app.config import Settings, get_settings, validate_payment_config
from app.main import app
from app.models import BillingCheckoutSession, BillingPayment, PaymentEvent, Subscription, User
from app.payments import breaker, checkout_providers
from app.providers import FlutterwaveProvider, PaystackProvider, ProviderError, flutterwave_amount
from app.quota import is_pro
from tests.helpers_runner import register, relaxed_rate_limits, run_db  # noqa: F401

HASH = "flw-secret-hash-" + "x" * 32
PLANS = {"flutterwave_pro_plan_id": "101", "flutterwave_pro_yearly_plan_id": "102", "flutterwave_pro_usd_plan_id": "103", "flutterwave_pro_usd_yearly_plan_id": "104"}
WEBHOOK = "/api/v1/billing/flutterwave/webhook"


class FakeFlutterwave:
    def __init__(self) -> None:
        self.transactions: dict[str, dict] = {}
        self.subscriptions: list[dict] = []
        self.initialized: list[dict] = []
        self.cancelled: list[str] = []
        self.activated: list[str] = []
        self.init_error: ProviderError | None = None
        self.verify_error: ProviderError | None = None

    def add_tx(self, **tx) -> dict:
        tx.setdefault("id", int(uuid4().int % 10**8))
        tx.setdefault("currency", "NGN")
        tx.setdefault("status", "successful")
        tx.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        tx.setdefault("payment_type", "card")
        self.transactions[str(tx["id"])] = tx
        return tx


@pytest.fixture(autouse=True)
def reset_breaker():
    breaker.reset()
    yield
    breaker.reset()


@pytest.fixture
def flw(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "flutterwave_secret_key", "FLWSECK_TEST-abc")
    monkeypatch.setattr(settings, "flutterwave_secret_hash", HASH)
    monkeypatch.setattr(settings, "paystack_secret_key", "")
    monkeypatch.setattr(settings, "payment_providers", "flutterwave,paystack")
    monkeypatch.setattr(settings, "billing_webhook_processing_enabled", True)
    for name, value in PLANS.items():
        monkeypatch.setattr(settings, name, value)
    fake = FakeFlutterwave()

    async def initialize(self, **kwargs):
        if fake.init_error:
            raise fake.init_error
        fake.initialized.append(kwargs)
        return {"authorization_url": f"https://checkout.flutterwave.test/{kwargs['reference']}", "reference": kwargs["reference"], "provider": "flutterwave"}

    async def verify(self, transaction_id):
        if fake.verify_error:
            raise fake.verify_error
        tx = fake.transactions.get(str(transaction_id))
        if not tx:
            raise ProviderError("flutterwave returned HTTP 404", provider="flutterwave", status_code=404)
        return dict(tx)

    async def verify_by_reference(self, reference):
        if fake.verify_error:
            raise fake.verify_error
        for tx in fake.transactions.values():
            if tx.get("tx_ref") == reference:
                return dict(tx)
        raise ProviderError("flutterwave returned HTTP 400: No transaction was found", provider="flutterwave", status_code=400)

    async def list_subscriptions(self, **filters):
        rows = fake.subscriptions
        if filters.get("transaction_id"):
            rows = [row for row in rows if str(row.get("transaction_id")) == str(filters["transaction_id"])]
        if filters.get("email"):
            rows = [row for row in rows if row["customer"]["customer_email"] == filters["email"]]
        if filters.get("status"):
            rows = [row for row in rows if row["status"] == filters["status"]]
        return [dict(row) for row in rows]

    async def cancel(self, subscription_id, email_token=None):
        fake.cancelled.append(subscription_id)
        return {"id": subscription_id, "status": "cancelled"}

    async def activate(self, subscription_id, email_token=None):
        fake.activated.append(subscription_id)
        return {"id": subscription_id, "status": "active"}

    monkeypatch.setattr(FlutterwaveProvider, "initialize_transaction", initialize)
    monkeypatch.setattr(FlutterwaveProvider, "verify_transaction", verify)
    monkeypatch.setattr(FlutterwaveProvider, "verify_by_reference", verify_by_reference)
    monkeypatch.setattr(FlutterwaveProvider, "list_subscriptions", list_subscriptions)
    monkeypatch.setattr(FlutterwaveProvider, "cancel_subscription", cancel)
    monkeypatch.setattr(FlutterwaveProvider, "enable_subscription", activate)
    return fake


def _email(client, headers) -> str:
    return client.get("/api/v1/me", headers=headers).json()["email"]


def _hook(client, payload: dict, signature: str | None = HASH):
    body = json.dumps(payload).encode()
    headers = {"verif-hash": signature} if signature is not None else {}
    return client.post(WEBHOOK, content=body, headers=headers)


def _subscription(client, user_id: str) -> Subscription | None:
    async def fetch(db):
        return await db.scalar(select(Subscription).where(Subscription.user_id == user_id, Subscription.status != "pending").order_by(Subscription.created_at.desc()))
    return run_db(client, fetch)


def _is_pro(client, user_id: str) -> bool:
    async def check(db):
        return await is_pro(db, await db.get(User, user_id))
    return run_db(client, check)


def _checkout_and_pay(client, fake: FakeFlutterwave, *, interval="month", currency="NGN", amount=999, sub_id=None, plan="101"):
    sub_id = sub_id or int(uuid4().int % 10**8)
    headers, user_id = register(client, "Flutter Runner")
    email = _email(client, headers)
    response = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": interval, "currency": currency}, headers=headers)
    assert response.status_code == 200, response.text
    checkout = response.json()
    assert checkout["provider"] == "flutterwave"
    tx = fake.add_tx(tx_ref=checkout["reference"], amount=amount, currency=currency, customer={"id": 77, "email": email})
    fake.subscriptions.append({"id": sub_id, "plan": int(plan), "status": "active", "transaction_id": tx["id"], "customer": {"id": 77, "customer_email": email}, "created_at": tx["created_at"]})
    hook = _hook(client, {"event": "charge.completed", "data": {"id": tx["id"], "tx_ref": checkout["reference"], "status": "successful", "amount": amount, "currency": currency}})
    assert hook.status_code == 200, hook.text
    return headers, user_id, email, checkout, tx | {"sub_id": str(sub_id)}


# --- Provider HTTP layer --------------------------------------------------------------------


async def test_provider_sends_major_units_plan_and_maps_errors(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "flutterwave_secret_key", "FLWSECK_TEST-abc")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/payments"):
            return httpx.Response(200, json={"status": "success", "message": "Hosted Link", "data": {"link": "https://checkout.flutterwave.com/v3/hosted/pay/abc"}})
        if "verify_by_reference" in request.url.path:
            return httpx.Response(503, json={"status": "error", "message": "down"})
        return httpx.Response(400, json={"status": "error", "message": "No transaction was found for this id"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        provider = FlutterwaveProvider(http)
        result = await provider.initialize_transaction(email="r@example.com", amount=1138900, currency="NGN", plan_code="102", metadata={"user_id": "u1"}, callback_url="https://twual.com/app/billing/result", reference="twual_ref", customer_name="Runner")
        assert result["authorization_url"].startswith("https://checkout.flutterwave.com/")
        body = json.loads(seen[0].content)
        assert body["amount"] == 11389 and body["payment_plan"] == 102 and body["tx_ref"] == "twual_ref"
        assert body["currency"] == "NGN" and body["customer"] == {"email": "r@example.com", "name": "Runner"}
        assert body["customizations"]["title"] == "Twual Pro" and body["customizations"]["description"] == "Twual Pro, billed by Lumicoria"
        assert body["customizations"]["logo"].endswith("/icons/icon-512.png")
        assert seen[0].headers["authorization"] == "Bearer FLWSECK_TEST-abc"
        with pytest.raises(ProviderError) as down:
            await provider.verify_by_reference("twual_ref")
        assert down.value.retryable and down.value.status_code == 503
        with pytest.raises(ProviderError) as missing:
            await provider.verify_transaction(42)
        assert not missing.value.retryable and missing.value.status_code == 400

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as http:
        with pytest.raises(ProviderError) as slow:
            await FlutterwaveProvider(http).verify_transaction(1)
        assert slow.value.retryable
    assert flutterwave_amount(99) == 0.99 and flutterwave_amount(99900) == 999 and flutterwave_amount(1129) == 11.29


# --- Checkout and failover ------------------------------------------------------------------


def test_flutterwave_checkout_uses_plan_and_minor_amount(flw) -> None:
    with TestClient(app) as client:
        headers, _ = register(client)
        response = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": "year", "currency": "NGN"}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["provider"] == "flutterwave"
        assert response.json()["authorization_url"].startswith("https://checkout.flutterwave.test/")
        call = flw.initialized[-1]
        assert call["amount"] == 1138900 and call["currency"] == "NGN" and call["plan_code"] == "102"
        status = client.get(f"/api/v1/billing/checkout/{response.json()['reference']}", headers=headers).json()
        assert status["provider"] == "flutterwave" and "Flutterwave" in status["message"]
        # The same choice again reuses the open checkout instead of creating another.
        again = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "interval": "year", "currency": "NGN"}, headers=headers)
        assert again.json()["reference"] == response.json()["reference"] and len(flw.initialized) == 1


def test_failover_to_flutterwave_when_paystack_is_down(flw, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "paystack_secret_key", "sk_test_x")
    monkeypatch.setattr(settings, "payment_providers", "paystack,flutterwave")
    monkeypatch.setattr(settings, "payment_failover_threshold", 1)
    paystack_calls: list[dict] = []

    async def paystack_down(self, **kwargs):
        paystack_calls.append(kwargs)
        raise ProviderError("paystack returned HTTP 502", provider="paystack", status_code=502, retryable=True)

    monkeypatch.setattr(PaystackProvider, "initialize_transaction", paystack_down)
    assert checkout_providers() == ["paystack", "flutterwave"]
    with TestClient(app) as client:
        headers, user_id = register(client)
        response = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["provider"] == "flutterwave" and len(paystack_calls) == 1

        async def sessions(db):
            rows = await db.scalars(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user_id))
            return sorted((row.provider, row.status) for row in rows.all())
        assert run_db(client, sessions) == [("flutterwave", "pending"), ("paystack", "failed")]

        # The breaker is open: the next Runner goes straight to Flutterwave.
        assert breaker.is_open("paystack")
        headers2, _ = register(client)
        second = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers2)
        assert second.json()["provider"] == "flutterwave" and len(paystack_calls) == 1

        # Both down: a clear 503, and nothing was granted.
        flw.init_error = ProviderError("flutterwave timed out", provider="flutterwave", retryable=True)
        headers3, user3 = register(client)
        down = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers3)
        assert down.status_code == 503 and "temporarily unavailable" in down.json()["detail"]
        assert not _is_pro(client, user3)

        health = client.get("/api/v1/admin/billing/health", headers=headers)
        assert health.status_code in {401, 403}  # admin only


def test_breaker_recovers_after_cooldown(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "payment_failover_threshold", 2)
    breaker.record_failure("paystack", "boom")
    assert not breaker.is_open("paystack")
    breaker.record_failure("paystack", "boom")
    assert breaker.is_open("paystack")
    assert breaker.ordered(["paystack", "flutterwave"]) == ["flutterwave", "paystack"]
    breaker.record_success("paystack")
    assert breaker.ordered(["paystack", "flutterwave"]) == ["paystack", "flutterwave"]


# --- Webhooks: verified by the API before value ---------------------------------------------


def test_webhook_rejects_bad_or_missing_hash(flw) -> None:
    with TestClient(app) as client:
        assert _hook(client, {"event": "charge.completed", "data": {"id": 1}}, signature="wrong").status_code == 401
        assert _hook(client, {"event": "charge.completed", "data": {"id": 1}}, signature=None).status_code == 401


def test_verified_charge_grants_pro_and_replay_is_idempotent(flw) -> None:
    with TestClient(app) as client:
        headers, user_id, _, checkout, tx = _checkout_and_pay(client, flw)
        assert _is_pro(client, user_id)
        subscription = _subscription(client, user_id)
        assert subscription.provider == "flutterwave" and subscription.provider_subscription_ref == tx["sub_id"]
        assert subscription.billing_interval == "month" and subscription.currency == "NGN"
        summary = client.get("/api/v1/billing/summary", headers=headers).json()
        assert summary["entitlement_active"] and summary["subscription"]["provider"] == "flutterwave"
        replay = _hook(client, {"event": "charge.completed", "data": {"id": tx["id"], "tx_ref": checkout["reference"], "status": "successful", "amount": 999, "currency": "NGN"}})
        assert replay.status_code == 200

        async def counts(db):
            events = await db.scalar(select(func.count(PaymentEvent.id)).where(PaymentEvent.provider == "flutterwave", PaymentEvent.provider_event_id.like(f"%:{tx['id']}:%")))
            payments = await db.scalar(select(func.count(BillingPayment.id)).where(BillingPayment.reference == checkout["reference"]))
            payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == checkout["reference"]))
            return events, payments, payment.provider, payment.amount, payment.status
        assert run_db(client, counts) == (1, 1, "flutterwave", 99900, "success")


def test_forged_body_is_ignored_when_api_disagrees(flw) -> None:
    with TestClient(app) as client:
        headers, user_id = register(client)
        checkout = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers).json()
        tx = flw.add_tx(tx_ref=checkout["reference"], amount=999, status="failed", customer={"id": 5, "email": _email(client, headers)})
        _hook(client, {"event": "charge.completed", "data": {"id": tx["id"], "tx_ref": checkout["reference"], "status": "successful", "amount": 999, "currency": "NGN"}})
        assert not _is_pro(client, user_id)
        # A body naming a transaction Flutterwave does not know grants nothing either.
        _hook(client, {"event": "charge.completed", "data": {"id": 123456789, "tx_ref": checkout["reference"], "status": "successful", "amount": 999}})
        assert not _is_pro(client, user_id)


@pytest.mark.parametrize(("amount", "currency"), [(100, "NGN"), (998.99, "NGN"), (999, "USD")])
def test_underpaid_or_wrong_currency_is_rejected(flw, amount, currency) -> None:
    with TestClient(app) as client:
        headers, user_id = register(client)
        checkout = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers).json()
        tx = flw.add_tx(tx_ref=checkout["reference"], amount=amount, currency=currency, customer={"id": 5, "email": _email(client, headers)})
        assert _hook(client, {"event": "charge.completed", "data": {"id": tx["id"]}}).status_code == 200
        assert not _is_pro(client, user_id)

        async def payment(db):
            row = await db.scalar(select(BillingPayment).where(BillingPayment.reference == checkout["reference"]))
            return row.status if row else None
        assert run_db(client, payment) == "rejected"


def test_usd_yearly_grant_uses_cents(flw) -> None:
    with TestClient(app) as client:
        _, user_id, _, _, _ = _checkout_and_pay(client, flw, interval="year", currency="USD", amount=11.29, plan="104")
        assert _is_pro(client, user_id)
        subscription = _subscription(client, user_id)
        assert subscription.billing_interval == "year" and subscription.currency == "USD"
        assert subscription.current_period_end.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc) + timedelta(days=360)


async def test_paystack_event_cannot_redeem_flutterwave_checkout(flw) -> None:
    from app.db import SessionLocal

    async with SessionLocal() as db:
        user = User(email=f"cross-{uuid4()}@example.com", full_name="Cross", password_hash="x", role="runner")
        db.add(user)
        await db.flush()
        reference = f"twual_{uuid4().hex}"
        db.add(BillingCheckoutSession(user_id=user.id, plan_code="twual_pro", provider="flutterwave", reference=reference, amount=99900, currency="NGN", billing_interval="month", status="pending"))
        await db.commit()
        outcome = await apply_provider_event(db, "charge.success", {"data": {"reference": reference, "amount": 99900, "currency": "NGN", "status": "success", "customer": {"email": "someone@example.com"}}}, provider="paystack")
        await db.commit()
        assert outcome in {"ignored_unknown_user", "ignored_unmatched"}
        assert not await is_pro(db, user)


# --- Renewals, cancellation, verification ---------------------------------------------------


def test_renewal_extends_period(flw) -> None:
    with TestClient(app) as client:
        _, user_id, email, _, paid = _checkout_and_pay(client, flw)
        first_end = _subscription(client, user_id).current_period_end
        later = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        renewal = flw.add_tx(tx_ref=f"flw-renewal-{uuid4().hex[:8]}", amount=999, customer={"id": 77, "email": email}, created_at=later)
        assert _hook(client, {"event": "charge.completed", "data": {"id": renewal["id"], "status": "successful"}}).status_code == 200
        subscription = _subscription(client, user_id)
        assert subscription.current_period_end > first_end and subscription.provider_subscription_ref == paid["sub_id"]
        assert subscription.last_payment_status == "success"


def test_cancellation_is_confirmed_before_applying(flw) -> None:
    with TestClient(app) as client:
        _, user_id, email, _, _ = _checkout_and_pay(client, flw)
        cancel = {"event": "subscription.cancelled", "data": {"status": "deactivated", "customer": {"email": email}, "plan": {"id": 101, "status": "cancel"}}}
        _hook(client, cancel)  # Flutterwave still lists it active: unconfirmed, ignored
        assert _subscription(client, user_id).status == "active"
        flw.subscriptions[-1]["status"] = "cancelled"
        cancel["data"]["status"] = "cancelled"  # a distinct delivery (the first is already recorded)
        _hook(client, cancel)
        subscription = _subscription(client, user_id)
        assert subscription.status == "non_renewing" and subscription.cancel_at_period_end
        assert _is_pro(client, user_id)  # access lasts until the paid period ends


def test_cancel_and_resume_go_to_flutterwave(flw) -> None:
    with TestClient(app) as client:
        headers, _, _, _, paid = _checkout_and_pay(client, flw)
        cancelled = client.post("/api/v1/billing/subscription/cancel", headers=headers)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "non_renewing"
        resumed = client.post("/api/v1/billing/subscription/resume", headers=headers)
        assert resumed.status_code == 200 and resumed.json()["status"] == "active"
        assert flw.cancelled == [paid["sub_id"]] and flw.activated == [paid["sub_id"]]


def test_verify_endpoint_reads_flutterwave(flw) -> None:
    with TestClient(app) as client:
        headers, user_id = register(client)
        checkout = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers).json()
        pending = client.post(f"/api/v1/billing/checkout/{checkout['reference']}/verify", headers=headers)
        assert pending.status_code == 200 and pending.json()["status"] == "pending"  # closed the page: no transaction yet
        flw.verify_error = ProviderError("flutterwave returned HTTP 503", provider="flutterwave", status_code=503, retryable=True)
        assert client.post(f"/api/v1/billing/checkout/{checkout['reference']}/verify", headers=headers).status_code == 503
        flw.verify_error = None
        flw.add_tx(tx_ref=checkout["reference"], amount=999, customer={"id": 8, "email": _email(client, headers)})
        done = client.post(f"/api/v1/billing/checkout/{checkout['reference']}/verify", headers=headers)
        assert done.json()["status"] == "success" and done.json()["entitlement_active"]
        assert _is_pro(client, user_id)


def test_pending_charge_waits_for_the_sweep(flw) -> None:
    with TestClient(app) as client:
        headers, user_id = register(client)
        checkout = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers).json()
        tx = flw.add_tx(tx_ref=checkout["reference"], amount=999, status="pending", customer={"id": 9, "email": _email(client, headers)})
        assert _hook(client, {"event": "charge.completed", "data": {"id": tx["id"], "status": "pending"}}).status_code == 200
        assert not _is_pro(client, user_id)
        # Flutterwave down during processing: the event also stays for the sweep.
        flw.transactions[str(tx["id"])]["status"] = "successful"
        flw.verify_error = ProviderError("flutterwave timed out", provider="flutterwave", retryable=True)

        async def sweep(db):
            return await reprocess_unprocessed_events(db, older_than_seconds=0)
        assert run_db(client, sweep)["processed"] == 0
        flw.verify_error = None
        assert run_db(client, sweep)["processed"] >= 1
        assert _is_pro(client, user_id)


def test_paystack_renewals_still_work_when_flutterwave_is_primary(flw, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "paystack_secret_key", "whsec-test")
    monkeypatch.setattr(get_settings(), "payment_providers", "flutterwave")
    with TestClient(app) as client:
        _, user_id = register(client)

        async def existing(db):
            db.add(Subscription(user_id=user_id, provider="paystack", plan_code="twual_pro", status="active", provider_subscription_ref=f"SUB_{uuid4().hex[:10]}", billing_interval="month", currency="NGN", current_period_end=datetime.now(timezone.utc)))
            await db.flush()
            return (await db.scalar(select(Subscription).where(Subscription.user_id == user_id))).provider_subscription_ref
        code = run_db(client, existing)
        body = json.dumps({"event": "charge.success", "data": {"id": int(uuid4().int % 10**9), "reference": f"ps_{uuid4().hex}", "status": "success", "amount": 99900, "currency": "NGN", "subscription": {"subscription_code": code}}}).encode()
        signature = hmac.new(b"whsec-test", body, hashlib.sha512).hexdigest()
        assert client.post("/api/v1/billing/paystack/webhook", content=body, headers={"x-paystack-signature": signature}).status_code == 202
        assert _is_pro(client, user_id)
        assert _subscription(client, user_id).provider == "paystack"


# --- Configuration --------------------------------------------------------------------------


def _config(**overrides) -> Settings:
    values = {"flutterwave_secret_key": "FLWSECK-live", "flutterwave_secret_hash": HASH, **PLANS, "payment_providers": "flutterwave"}
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"flutterwave_secret_hash": "short"}, "FLUTTERWAVE_SECRET_HASH"),
        ({"flutterwave_pro_plan_id": ""}, "FLUTTERWAVE_PRO_PLAN_ID"),
        ({"flutterwave_pro_yearly_plan_id": ""}, "FLUTTERWAVE_PRO_YEARLY_PLAN_ID"),
        ({"flutterwave_pro_usd_yearly_plan_id": ""}, "FLUTTERWAVE_PRO_USD_PLAN_ID"),
        ({"payment_providers": "flutterwave,stripe"}, "unknown providers"),
        ({"payment_providers": "paystack"}, "PAYMENT_PROVIDERS"),
        ({"flutterwave_secret_key": ""}, "PAYMENT_PROVIDERS"),
    ],
)
def test_payment_config_rejects_incomplete(overrides, message) -> None:
    with pytest.raises(RuntimeError, match=message):
        validate_payment_config(_config(**overrides))


def test_payment_config_accepts_each_setup() -> None:
    validate_payment_config(_config())
    validate_payment_config(_config(flutterwave_pro_usd_plan_id="", flutterwave_pro_usd_yearly_plan_id=""))
    validate_payment_config(_config(payment_providers="paystack,flutterwave", paystack_secret_key="sk_live_x", paystack_pro_plan_code="PLN_m", paystack_pro_yearly_plan_code="PLN_y"))


def test_plans_show_what_flutterwave_can_sell(flw, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "flutterwave_pro_usd_plan_id", "")
    monkeypatch.setattr(get_settings(), "flutterwave_pro_usd_yearly_plan_id", "")
    with TestClient(app) as client:
        pro = next(plan for plan in client.get("/api/v1/billing/plans").json() if plan["code"] == "twual_pro")
        available = {(row["interval"], row["currency"]): row["available"] for row in pro["prices"]}
        assert available == {("month", "NGN"): True, ("year", "NGN"): True, ("month", "USD"): False, ("year", "USD"): False}
        headers, _ = register(client)
        refused = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro", "currency": "USD"}, headers=headers)
        assert refused.status_code == 409


def test_admin_health_lists_both_providers(flw, monkeypatch) -> None:
    from sqlalchemy import update

    monkeypatch.setattr(get_settings(), "paystack_secret_key", "sk_test_x")
    monkeypatch.setattr(get_settings(), "payment_providers", "flutterwave,paystack")
    breaker.record_failure("paystack", "paystack returned HTTP 502")
    with TestClient(app) as client:
        headers, user_id = register(client)
        run_db(client, lambda db: db.execute(update(User).where(User.id == user_id).values(role="admin")))
        health = client.get("/api/v1/admin/billing/health", headers=headers)
        assert health.status_code == 200, health.text
        body = health.json()
        assert body["checkout_order"] == ["flutterwave", "paystack"]
        providers = {row["name"]: row for row in body["providers"]}
        assert providers["flutterwave"]["takes_checkouts"] and providers["flutterwave"]["environment"] == "test"
        assert providers["flutterwave"]["plans"] == {"month_ngn": True, "year_ngn": True, "month_usd": True, "year_usd": True}
        assert providers["paystack"]["consecutive_failures"] == 1 and "502" in providers["paystack"]["last_error"]
        assert "sk_test_x" not in health.text and HASH not in health.text


async def test_paystack_checkout_says_billed_by_parent_company(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "paystack_secret_key", "sk_test_x")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": True, "data": {"authorization_url": "https://checkout.paystack.com/abc", "reference": "r1"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await PaystackProvider(http).initialize_transaction(email="r@example.com", amount=99900, currency="NGN", plan_code="PLN_m", metadata={"user_id": "u1"}, callback_url="https://twual.com/app/billing/result", reference="r1")
    body = json.loads(seen[0].content)
    assert body["plan"] == "PLN_m" and body["metadata"]["user_id"] == "u1"
    fields = {field["variable_name"]: field["value"] for field in body["metadata"]["custom_fields"]}
    assert fields == {"product": "Twual Pro", "billed_by": "Lumicoria, the company behind Twual"}


# --- Guards ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"flutterwave_secret_key": "FLWSECK_TEST-abc"},
        {"flutterwave_secret_key": "FLWSECK-abc-TEST"},
        {"payment_providers": "paystack,flutterwave", "paystack_secret_key": "sk_test_abc", "paystack_pro_plan_code": "PLN_m", "paystack_pro_yearly_plan_code": "PLN_y"},
    ],
)
def test_production_refuses_test_payment_keys(overrides) -> None:
    with pytest.raises(RuntimeError, match="live"):
        validate_payment_config(_config(**overrides))
    validate_payment_config(_config(**overrides, payment_allow_test_keys=True))  # staging opt-in


def test_oversized_webhooks_are_refused(flw, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "paystack_secret_key", "whsec-test")
    big = json.dumps({"event": "charge.completed", "data": {"id": 1, "pad": "x" * 300_000}}).encode()
    with TestClient(app) as client:
        assert client.post(WEBHOOK, content=big, headers={"verif-hash": HASH}).status_code == 413
        signature = hmac.new(b"whsec-test", big, hashlib.sha512).hexdigest()
        assert client.post("/api/v1/billing/paystack/webhook", content=big, headers={"x-paystack-signature": signature}).status_code == 413


def test_rejected_requests_fail_over_without_tripping_the_breaker(flw, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "paystack_secret_key", "sk_test_x")
    monkeypatch.setattr(settings, "payment_providers", "paystack,flutterwave")
    monkeypatch.setattr(settings, "payment_failover_threshold", 1)

    async def rejected(self, **kwargs):
        raise ProviderError("paystack returned HTTP 400: Invalid email", provider="paystack", status_code=400)

    monkeypatch.setattr(PaystackProvider, "initialize_transaction", rejected)
    with TestClient(app) as client:
        headers, _ = register(client)
        response = client.post("/api/v1/billing/checkout", json={"plan": "twual_pro"}, headers=headers)
        assert response.status_code == 200 and response.json()["provider"] == "flutterwave"
    assert not breaker.is_open("paystack")


def test_admin_plan_check_compares_with_catalogue(flw, monkeypatch) -> None:
    from sqlalchemy import update

    settings = get_settings()
    monkeypatch.setattr(settings, "paystack_secret_key", "sk_test_x")
    for name, value in {"paystack_pro_plan_code": "PLN_m", "paystack_pro_yearly_plan_code": "PLN_y", "paystack_pro_usd_plan_code": "", "paystack_pro_usd_yearly_plan_code": ""}.items():
        monkeypatch.setattr(settings, name, value)
    paystack_plans = {"PLN_m": {"name": "Twual Pro (Monthly)", "amount": 99900, "currency": "NGN", "interval": "monthly"}, "PLN_y": {"name": "Twual Pro (Yearly)", "amount": 1138900, "currency": "NGN", "interval": "monthly"}}
    flutterwave_plans = {"101": {"name": "Twual Pro (Monthly)", "amount": 999, "currency": "NGN", "interval": "monthly", "status": "active"}, "102": {"name": "Twual Pro (Yearly)", "amount": 11389, "currency": "NGN", "interval": "yearly", "status": "active"}, "103": {"amount": 0.99, "currency": "USD", "interval": "monthly", "status": "active"}, "104": {"amount": 11.29, "currency": "NGN", "interval": "yearly", "status": "cancelled"}}

    async def paystack_plan(self, code):
        return paystack_plans[code]

    async def flutterwave_plan(self, plan_id):
        return flutterwave_plans[str(plan_id)]

    monkeypatch.setattr(PaystackProvider, "fetch_plan", paystack_plan)
    monkeypatch.setattr(FlutterwaveProvider, "fetch_plan", flutterwave_plan)
    with TestClient(app) as client:
        headers, user_id = register(client)
        assert client.post("/api/v1/admin/billing/plans/check", headers=headers).status_code == 403
        run_db(client, lambda db: db.execute(update(User).where(User.id == user_id).values(role="admin")))
        body = client.post("/api/v1/admin/billing/plans/check", headers=headers).json()
    assert body["ok"] is False
    rows = {(row["provider"], row["interval"], row["currency"]): row for row in body["plans"]}
    assert rows[("paystack", "month", "NGN")]["ok"]
    assert any("interval" in problem for problem in rows[("paystack", "year", "NGN")]["problems"])
    assert rows[("paystack", "month", "USD")]["status"] == "not_set" and rows[("paystack", "month", "USD")]["ok"]
    assert rows[("flutterwave", "month", "NGN")]["ok"] and rows[("flutterwave", "year", "NGN")]["ok"] and rows[("flutterwave", "month", "USD")]["ok"]
    usd_year = rows[("flutterwave", "year", "USD")]["problems"]
    assert any("currency" in problem for problem in usd_year) and "plan is not active" in usd_year
