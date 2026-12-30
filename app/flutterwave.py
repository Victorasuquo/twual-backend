"""Flutterwave events, translated into Twual's internal billing events.

A Flutterwave webhook is admitted by its ``verif-hash`` header, which is a shared secret and not
a signature over the body. Nothing in a webhook body is trusted on its own:

- ``charge.completed`` is re-read from ``GET /transactions/{id}/verify``; only that response is
  used, so a forged or replayed body cannot change the amount, currency, status or reference.
- ``subscription.cancelled`` is confirmed with ``GET /subscriptions`` (a cancelled subscription
  on one of our plans for that customer) before anything is marked non-renewing.

The verified transaction becomes the same internal event shape ``billing.apply_provider_event``
already guards for Paystack: a matching checkout, known subscription or configured plan, an
amount at least the price, and the price's currency. Amounts are converted from Flutterwave's
major units (999, 0.99) to minor units (99900, 99).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from .config import get_settings
from .providers import FlutterwaveProvider, ProviderError

logger = logging.getLogger("twual.billing.flutterwave")

PROVIDER = "flutterwave"


@dataclass
class Normalised:
    """``event`` is charge.success | charge.failed | subscription.not_renew, or None to ignore.

    ``pending`` means the transaction is not final yet: keep the event and try again later.
    """

    event: str | None
    data: dict = field(default_factory=dict)
    pending: bool = False
    reason: str = ""


def to_minor(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int((Decimal(str(value)) * 100).quantize(Decimal(1)))
    except (InvalidOperation, ValueError):
        return None


def configured_plan_ids() -> set[str]:
    settings = get_settings()
    ids = (
        settings.flutterwave_pro_plan_id,
        settings.flutterwave_pro_yearly_plan_id,
        settings.flutterwave_pro_usd_plan_id,
        settings.flutterwave_pro_usd_yearly_plan_id,
    )
    return {str(item).strip() for item in ids if str(item or "").strip()}


def _meta(tx: dict) -> dict:
    meta = tx.get("meta")
    if isinstance(meta, dict):
        return meta
    if isinstance(meta, list):  # older responses: [{"metaname": ..., "metavalue": ...}]
        return {str(item.get("metaname")): item.get("metavalue") for item in meta if isinstance(item, dict) and item.get("metaname")}
    return {}


def _digits(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text if text.isdigit() else None


def transaction_data(tx: dict, subscription: dict | None = None) -> dict:
    """A verified Flutterwave transaction as an internal (Paystack-shaped) event payload."""
    customer = tx.get("customer") if isinstance(tx.get("customer"), dict) else {}
    status = str(tx.get("status") or "").lower()
    data: dict = {
        "id": str(tx.get("id")) if tx.get("id") is not None else None,
        "reference": str(tx.get("tx_ref")) if tx.get("tx_ref") else None,
        "status": "success" if status == "successful" else status,
        "amount": to_minor(tx.get("amount")),
        "currency": str(tx.get("currency") or "").upper() or None,
        "paid_at": tx.get("created_at"),
        "channel": tx.get("payment_type"),
        "customer": {
            "email": customer.get("email") or customer.get("customer_email"),
            "customer_code": str(customer["id"]) if customer.get("id") is not None else None,
        },
        "metadata": _meta(tx),
    }
    plan = tx.get("payment_plan") or tx.get("plan")
    if subscription:
        data["subscription_code"] = str(subscription.get("id"))
        plan = plan or subscription.get("plan")
    if plan not in (None, ""):
        data["plan"] = {"plan_code": str(plan)}
    return data


def _newest(items: list[dict]) -> dict | None:
    return max(items, key=lambda item: (str(item.get("created_at") or ""), int(_digits(item.get("id")) or 0))) if items else None


async def link_subscription(client: FlutterwaveProvider, tx: dict, *, strict: bool) -> dict | None:
    """The Flutterwave subscription this payment belongs to, if any.

    A first payment is found by its transaction id; a renewal by the customer's active
    subscriptions. Only subscriptions on our configured plans count. With ``strict`` a provider
    outage raises (the webhook is retried); otherwise the payment is applied without the link.
    """
    plans = configured_plan_ids()
    customer = tx.get("customer") if isinstance(tx.get("customer"), dict) else {}
    email = customer.get("email")
    try:
        candidates = await client.list_subscriptions(transaction_id=_digits(tx.get("id")))
        if not candidates and email:
            candidates = await client.list_subscriptions(email=email, status="active")
    except ProviderError as exc:
        if strict and exc.retryable:
            raise
        logger.warning("flutterwave_subscription_lookup_failed", extra={"error": str(exc)})
        return None
    ours = [item for item in candidates if not plans or str(item.get("plan")) in plans]
    active = [item for item in ours if str(item.get("status") or "").lower() == "active"]
    return _newest(active or ours)


async def from_transaction(client: FlutterwaveProvider, tx: dict, *, strict: bool = True) -> Normalised:
    status = str(tx.get("status") or "").lower()
    if status == "successful":
        subscription = await link_subscription(client, tx, strict=strict)
        return Normalised("charge.success", transaction_data(tx, subscription))
    if status == "failed":
        return Normalised("charge.failed", transaction_data(tx))
    return Normalised(None, transaction_data(tx), pending=True, reason=f"status_{status or 'unknown'}")


async def normalise_webhook(payload: dict, client: FlutterwaveProvider | None = None) -> Normalised:
    """Verify a stored Flutterwave webhook against the API and translate it."""
    client = client or FlutterwaveProvider()
    event = str(payload.get("event") or payload.get("event.type") or "").strip()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    if event in {"charge.completed", "CARD_TRANSACTION", "BANK_TRANSFER_TRANSACTION"}:
        transaction_id = _digits(data.get("id"))
        if not transaction_id:
            return Normalised(None, reason="malformed")
        tx = await client.verify_transaction(transaction_id)
        if str(tx.get("id")) != transaction_id:
            return Normalised(None, reason="verification_mismatch")
        return await from_transaction(client, tx)

    if event == "subscription.cancelled":
        customer = data.get("customer") if isinstance(data.get("customer"), dict) else {}
        plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
        email = customer.get("email") or customer.get("customer_email")
        plan_id = _digits(plan.get("id"))
        if not email or not plan_id or plan_id not in configured_plan_ids():
            return Normalised(None, reason="unknown_plan")
        cancelled = [item for item in await client.list_subscriptions(email=email, status="cancelled") if str(item.get("plan")) == plan_id]
        subscription = _newest(cancelled)
        if not subscription:
            return Normalised(None, reason="unconfirmed")
        return Normalised("subscription.not_renew", {"subscription_code": str(subscription.get("id")), "status": "cancelled", "customer": {"email": email}, "plan": {"plan_code": plan_id}})

    return Normalised(None, reason="ignored_event")


def webhook_event_id(payload: dict, body: bytes) -> str:
    """Idempotency key from the body: event, transaction or plan, and status."""
    import hashlib

    event = str(payload.get("event") or payload.get("event.type") or "unknown")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    identifier = _digits(data.get("id"))
    if identifier:
        return f"flutterwave:{event}:{identifier}:{str(data.get('status') or '').lower()}"
    return f"flutterwave:{event}:sha256:{hashlib.sha256(body).hexdigest()}"
