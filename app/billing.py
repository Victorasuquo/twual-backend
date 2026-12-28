"""Billing state transitions and Paystack event handling.

Paystack is the payment authority; this module owns the local, idempotent
subscription and entitlement projection exposed to Twual users.
"""

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from .config import get_settings
from .db import SessionLocal
from .models import BillingCheckoutSession, BillingPayment, Entitlement, PaymentEvent, Subscription


def parse_provider_datetime(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def provider_subscription_code(data: dict) -> str | None:
    nested = data.get("subscription") if isinstance(data.get("subscription"), dict) else {}
    value = data.get("subscription_code") or nested.get("subscription_code") or nested.get("subscription_code")
    return str(value) if value else None


async def ensure_plus_entitlement(db, user_id: str, expires_at: datetime | None = None) -> None:
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user_id, Entitlement.code == "twual_plus"))
    if not entitlement:
        db.add(Entitlement(user_id=user_id, code="twual_plus", source="paystack", status="active", expires_at=expires_at))
    else:
        entitlement.status = "active"
        entitlement.expires_at = expires_at


async def process_payment_event_by_id(event_id: str) -> None:
    """Process a persisted event in a fresh session (safe for background work)."""
    async with SessionLocal() as db:
        event = await db.get(PaymentEvent, event_id)
        if not event or event.processed:
            return
        await apply_provider_event(db, event.event_type, event.payload)
        event.processed = True
        await db.commit()


async def apply_provider_event(db, event_name: str, payload: dict) -> None:
    data = payload.get("data", {}) or {}
    metadata = data.get("metadata", {}) or {}
    if isinstance(metadata, str):
        metadata = {}
    reference = str(data.get("reference")) if data.get("reference") else None
    checkout = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference)) if reference else None
    user_id = str(metadata.get("user_id")) if metadata.get("user_id") else (checkout.user_id if checkout else None)
    subscription_ref = provider_subscription_code(data)
    nested_subscription = data.get("subscription") if isinstance(data.get("subscription"), dict) else {}
    subscription_token = data.get("email_token") or nested_subscription.get("email_token")
    subscription = None
    if subscription_ref:
        subscription = await db.scalar(select(Subscription).where(Subscription.provider_subscription_ref == subscription_ref))
    if not subscription and user_id:
        subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user_id, Subscription.plan_code == "twual_plus").order_by(Subscription.created_at.desc()))

    success = event_name in {"charge.success", "subscription.create", "invoice.update"} and (event_name != "invoice.update" or str(data.get("status", "")).lower() in {"success", "paid"})
    failed = event_name in {"charge.failed", "invoice.payment_failed"} or (event_name == "invoice.update" and str(data.get("status", "")).lower() in {"failed", "past_due"})
    period_end = parse_provider_datetime(data.get("next_payment_date")) or parse_provider_datetime(data.get("paid_at"))

    if user_id and success:
        if not subscription:
            subscription = Subscription(user_id=user_id, plan_code="twual_plus", status="active")
            db.add(subscription)
            await db.flush()
        subscription.status = "active"
        subscription.last_payment_status = "success"
        subscription.provider_subscription_ref = subscription_ref or subscription.provider_subscription_ref
        subscription.provider_subscription_token = str(subscription_token) if subscription_token else subscription.provider_subscription_token
        customer = data.get("customer")
        if isinstance(customer, dict) and customer.get("customer_code"):
            subscription.provider_customer_ref = str(customer["customer_code"])
        if period_end:
            subscription.current_period_end = period_end
        subscription.cancel_at_period_end = False
        if checkout:
            checkout.status = "paid"
        await ensure_plus_entitlement(db, user_id, subscription.current_period_end)

        if reference and event_name in {"charge.success", "invoice.update"}:
            payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == reference))
            if not payment:
                payment = BillingPayment(user_id=user_id, checkout_session_id=checkout.id if checkout else None, subscription_id=subscription.id, reference=reference, amount=int(data.get("amount") or (checkout.amount if checkout else 0)), currency=str(data.get("currency") or get_settings().paystack_currency), channel=data.get("channel"), status="success", paid_at=parse_provider_datetime(data.get("paid_at")), provider_transaction_id=str(data.get("id")) if data.get("id") else None, provider_payload=payload)
                db.add(payment)
            else:
                payment.status = "success"
                payment.provider_payload = payload
    elif user_id and failed:
        if subscription:
            subscription.last_payment_status = "failed"
        if checkout:
            checkout.status = "failed"
        if reference and user_id:
            payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == reference))
            if payment:
                payment.status = "failed"
            else:
                db.add(BillingPayment(user_id=user_id, checkout_session_id=checkout.id if checkout else None, subscription_id=subscription.id if subscription else None, reference=reference, amount=int(data.get("amount") or (checkout.amount if checkout else 0)), currency=str(data.get("currency") or get_settings().paystack_currency), status="failed", provider_payload=payload))
    elif subscription_ref and event_name in {"subscription.not_renew", "subscription.not_renewing"}:
        if subscription:
            subscription.status = "non_renewing"
            subscription.cancel_at_period_end = True
            subscription.last_payment_status = "success"
    elif subscription_ref and event_name == "subscription.disable":
        if subscription:
            subscription.status = "cancelled"
            subscription.cancelled_at = datetime.now(timezone.utc)
            subscription.cancel_at_period_end = True
            entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == subscription.user_id, Entitlement.code == "twual_plus", Entitlement.status == "active"))
            if entitlement:
                entitlement.status = "inactive"


async def verify_and_apply_charge(db, payload: dict) -> dict:
    """Apply a Paystack verify response as a normalized charge.success event."""
    data = payload.get("data", payload) or {}
    normalized = {"event": "charge.success", "data": data}
    await apply_provider_event(db, "charge.success", normalized)
    return data
