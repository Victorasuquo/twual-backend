import hashlib
import hmac
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.providers import verify_paystack_signature


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


def test_paystack_signature_is_verified() -> None:
    settings = get_settings()
    previous = settings.paystack_secret_key
    try:
        settings.paystack_secret_key = "test-secret"
        body = b'{"event":"charge.success","data":{"reference":"ref-1"}}'
        signature = hmac.new(b"test-secret", body, hashlib.sha512).hexdigest()
        assert verify_paystack_signature(body, signature)
        assert not verify_paystack_signature(body, "bad-signature")
    finally:
        settings.paystack_secret_key = previous


def test_runner_can_read_billing_summary_without_provider_credentials() -> None:
    email = f"billing-{uuid4()}@example.com"
    with TestClient(app) as client:
        registration = client.post("/api/v1/auth/register", json={"email": email, "full_name": "Billing Runner", "password": "password123", "accept_terms": True})
        assert registration.status_code == 201
        token = registration.json()["access_token"]
        plans = client.get("/api/v1/billing/plans")
        assert plans.status_code == 200
        by_code = {plan["code"]: plan for plan in plans.json()}
        assert set(by_code) == {"twual_free", "twual_pro", "twual_pro_ai"}
        assert by_code["twual_pro"]["display_name"] == "Twual Pro"
        assert by_code["twual_pro"]["price_minor"] == 99900
        assert by_code["twual_pro"]["features"][0] == "Unlimited opportunities every day"
        summary = client.get("/api/v1/billing/summary", headers={"Authorization": f"Bearer {token}"})
        assert summary.status_code == 200
        assert summary.json()["current_plan"]["code"] == "twual_free"
        assert summary.json()["entitlement_active"] is False
        assert client.get("/api/v1/billing/payments", headers={"Authorization": f"Bearer {token}"}).json() == []
