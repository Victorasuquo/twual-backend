"""Billing state transitions and payment-provider event handling.

Paystack and Flutterwave are the payment authorities (``payments.py`` picks the checkout order
and fails over between them); this module owns the local, idempotent subscription and
entitlement projection exposed to Twual users. Every event is applied for one provider: a
checkout, subscription or plan code of one provider never matches an event from the other.
Flutterwave events are first verified with Flutterwave's API (``flutterwave.py``) and translated
to the same internal event shape, so both providers pass the same grant rules below.

Twual Pro (plan code ``twual_pro``) is the only paid tier. Rows written under the legacy code
``twual_plus`` keep working and are treated as Pro everywhere. Pro is sold at four prices (the
catalogue, ``pro_prices``): monthly or yearly, in NGN or USD, each with its own Paystack plan
code (and Flutterwave plan id). Twual Pro AI (``twual_pro_ai``) is listed as coming soon and can never be bought.

Grant rules (each one closes an exploit):
- Pro is granted only when the event matches a BillingCheckoutSession by reference, a known
  Subscription by subscription code, or one of the configured Paystack plan codes, AND the amount
  is at least that price AND the currency is that price's currency. The expected price comes from
  the checkout session, else the event's plan code, else the subscription's recorded price, else
  monthly NGN. Metadata alone never grants anything.
- The paid period is one month or twelve months by the price's interval (Paystack's
  next_payment_date wins when present).
- Users are resolved from the checkout session, then metadata, then subscription_code, then
  customer.customer_code, then the customer email (renewals carry no metadata).
- ``period_end`` comes from next_payment_date, or paid_at plus the plan interval; never paid_at.
- Entitlement ``expires_at`` is enforced by readers (quota.is_pro, billing summary).

Background sweep: ``reprocess_unprocessed_events(db)`` retries webhook events whose
background processing failed. Workstream B's worker should call it periodically.
"""

from __future__ import annotations

import calendar
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .config import get_settings
from .db import SessionLocal
from .models import (
    BillingCheckoutSession,
    BillingPayment,
    BillingPlan,
    Entitlement,
    PaymentEvent,
    Subscription,
    User,
)

logger = logging.getLogger("twual.billing")

PRO_CODE = "twual_pro"
LEGACY_PRO_CODES = ("twual_plus",)
PRO_CODES = (PRO_CODE, *LEGACY_PRO_CODES)
FREE_CODE = "twual_free"
PRO_DISPLAY_NAME = "Twual Pro"
PRO_FEATURES = [
    "Unlimited opportunities every day",
    "Early alerts on new matches",
    "Application tracking reminders",
    "Priority support",
]
FREE_FEATURES = [
    "5 opportunities a day, every category",
    "Personalised Line and Locker",
    "Reels and shared links",
]
PRO_AI_CODE = "twual_pro_ai"
PRO_AI_DISPLAY_NAME = "Twual Pro AI"
PRO_AI_FEATURES = [
    "Everything in Twual Pro",
    "AI CV review, tailored to each opportunity",
    "AI-drafted application essays and cover letters",
    "AI eligibility check before you apply",
    "Interview prep with AI",
]
PRO_AI_USD_MONTHLY_CENTS = 500
REQUIRED_CURRENCY = "NGN"  # the default (and legacy) price currency
CURRENCIES = ("NGN", "USD")
INTERVALS = ("month", "year")
# Paystack plan intervals for our two billing intervals.
PAYSTACK_INTERVAL = {"month": "monthly", "year": "annually"}
# Renewal charges land shortly after the period ends; keep Pro alive meanwhile.
RENEWAL_GRACE = timedelta(hours=24)


@dataclass
class PlanDefinition:
    code: str
    display_name: str
    price_minor: int
    currency: str
    interval: str
    features: list[str] = field(default_factory=list)
    paystack_plan_code: str | None = None
    active: bool = True


@dataclass(frozen=True)
class Price:
    """One purchasable Twual Pro price. ``available`` is False when its plan code is unset."""

    plan: str
    interval: str  # month | year
    currency: str  # NGN | USD
    amount_minor: int  # kobo or cents
    paystack_plan_code: str | None
    available: bool
    flutterwave_plan_id: str | None = None
    providers: tuple[str, ...] = ()  # who can sell it now, in checkout order

    def plan_for(self, provider: str) -> str | None:
        return self.flutterwave_plan_id if provider == "flutterwave" else self.paystack_plan_code

    @property
    def paystack_interval(self) -> str:
        return PAYSTACK_INTERVAL[self.interval]


def normalise_interval(value: str | None) -> str:
    value = (value or "month").strip().lower()
    if value in {"year", "yearly", "annual", "annually"}:
        return "year"
    return "month"


def format_minor(amount_minor: int, currency: str) -> str:
    """₦11,389 / $11.29 / $5: no decimals when the amount is whole, two otherwise."""
    major = amount_minor / 100
    symbol = "₦" if currency == "NGN" else "$"
    if amount_minor % 100 == 0:
        return f"{symbol}{int(major):,}"
    return f"{symbol}{major:,.2f}"


async def pro_prices(db) -> list[Price]:
    """The Twual Pro catalogue: (month|year) x (NGN|USD).

    Paystack sells monthly NGN even without a plan code (a one-off charge; production requires
    the code) and every other price with its plan code. Flutterwave sells a price only with its
    payment plan id. ``providers`` lists who can sell each price, in checkout order.
    """
    from .payments import checkout_providers

    settings = get_settings()
    enabled = checkout_providers()
    row = await db.scalar(select(BillingPlan).where(BillingPlan.code == PRO_CODE))
    monthly_ngn = int(row.price_minor if row and row.price_minor else settings.paystack_pro_amount)
    codes = {
        ("month", "NGN"): configured_paystack_plan_code(row),
        ("year", "NGN"): settings.paystack_pro_yearly_plan_code,
        ("month", "USD"): settings.paystack_pro_usd_plan_code,
        ("year", "USD"): settings.paystack_pro_usd_yearly_plan_code,
    }
    amounts = {
        ("month", "NGN"): monthly_ngn,
        ("year", "NGN"): int(settings.paystack_pro_yearly_amount),
        ("month", "USD"): int(settings.paystack_pro_usd_amount),
        ("year", "USD"): int(settings.paystack_pro_usd_yearly_amount),
    }
    flutterwave_ids = {
        ("month", "NGN"): settings.flutterwave_pro_plan_id,
        ("year", "NGN"): settings.flutterwave_pro_yearly_plan_id,
        ("month", "USD"): settings.flutterwave_pro_usd_plan_id,
        ("year", "USD"): settings.flutterwave_pro_usd_yearly_plan_id,
    }
    prices = []
    for currency in CURRENCIES:
        for interval in INTERVALS:
            code = codes[(interval, currency)] or None
            flw = str(flutterwave_ids[(interval, currency)] or "").strip() or None
            can_sell = {
                "paystack": (interval, currency) == ("month", "NGN") or bool(code),
                "flutterwave": bool(flw),
            }
            sellers = tuple(name for name in enabled if can_sell.get(name))
            prices.append(Price(PRO_CODE, interval, currency, amounts[(interval, currency)], code, bool(sellers), flw, sellers))
    return prices


async def find_price(db, interval: str | None, currency: str | None) -> Price:
    interval = normalise_interval(interval)
    currency = (currency or REQUIRED_CURRENCY).upper()
    for price in await pro_prices(db):
        if price.interval == interval and price.currency == currency:
            return price
    raise LookupError(f"No Twual Pro price for {interval}/{currency}")


async def price_for_plan_code(db, plan_code: str | None, provider: str = "paystack") -> Price | None:
    """The catalogue price whose plan code (Paystack) or plan id (Flutterwave) this is."""
    if not plan_code:
        return None
    for price in await pro_prices(db):
        own = price.plan_for(provider)
        if own and own == str(plan_code):
            return price
    return None


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def entitlement_is_current(entitlement: Entitlement | None, at: datetime | None = None) -> bool:
    if not entitlement or entitlement.status != "active":
        return False
    expires = as_utc(entitlement.expires_at)
    return expires is None or expires > (at or now_utc())


def configured_paystack_plan_code(row: BillingPlan | None = None) -> str:
    settings = get_settings()
    return settings.paystack_pro_plan_code or (row.paystack_plan_code if row else None) or settings.paystack_plus_plan_code or ""


def free_plan() -> PlanDefinition:
    return PlanDefinition(code=FREE_CODE, display_name="Twual Free", price_minor=0, currency=REQUIRED_CURRENCY, interval="monthly", features=list(FREE_FEATURES))


async def pro_plan(db) -> PlanDefinition:
    """The Pro plan: code-defined, optionally overridden by a ``twual_pro`` BillingPlan row."""
    settings = get_settings()
    row = await db.scalar(select(BillingPlan).where(BillingPlan.code == PRO_CODE))
    price = row.price_minor if row and row.price_minor else settings.paystack_pro_amount
    return PlanDefinition(
        code=PRO_CODE,
        display_name=PRO_DISPLAY_NAME,
        price_minor=int(price),
        currency=REQUIRED_CURRENCY,
        interval=(row.interval if row else None) or "monthly",
        features=list(row.features) if row and row.features else list(PRO_FEATURES),
        paystack_plan_code=configured_paystack_plan_code(row) or None,
        active=row.active if row else True,
    )


async def active_pro_entitlement(db, user_id: str) -> Entitlement | None:
    rows = await db.scalars(select(Entitlement).where(Entitlement.user_id == user_id, Entitlement.code.in_(PRO_CODES), Entitlement.status == "active"))
    current = [item for item in rows.all() if entitlement_is_current(item)]
    if not current:
        return None
    return max(current, key=lambda item: as_utc(item.expires_at) or datetime.max.replace(tzinfo=timezone.utc))


async def latest_pro_subscription(db, user_id: str, provider: str | None = None) -> Subscription | None:
    query = select(Subscription).where(Subscription.user_id == user_id, Subscription.plan_code.in_(PRO_CODES))
    if provider:
        query = query.where(Subscription.provider == provider)
    return await db.scalar(query.order_by(Subscription.created_at.desc(), Subscription.id.desc()))


def parse_provider_datetime(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def add_interval(start: datetime, interval: str | None) -> datetime:
    interval = (interval or "monthly").lower()
    if interval == "hourly":
        return start + timedelta(hours=1)
    if interval == "daily":
        return start + timedelta(days=1)
    if interval == "weekly":
        return start + timedelta(weeks=1)
    months = {"monthly": 1, "quarterly": 3, "biannually": 6, "annually": 12, "yearly": 12}.get(interval, 1)
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return start.replace(year=year, month=month, day=day)


def provider_subscription_code(data: dict) -> str | None:
    nested = data.get("subscription") if isinstance(data.get("subscription"), dict) else {}
    value = data.get("subscription_code") or nested.get("subscription_code")
    return str(value) if value else None


def _plan_info(data: dict) -> dict:
    for candidate in (data.get("plan"), (data.get("subscription") or {}).get("plan") if isinstance(data.get("subscription"), dict) else None, data.get("plan_object")):
        if isinstance(candidate, dict) and candidate:
            return candidate
    return {}


def _customer(data: dict) -> dict:
    customer = data.get("customer")
    return customer if isinstance(customer, dict) else {}


def event_period_end(data: dict, interval: str | None) -> datetime:
    nested = data.get("subscription") if isinstance(data.get("subscription"), dict) else {}
    explicit = parse_provider_datetime(data.get("next_payment_date")) or parse_provider_datetime(nested.get("next_payment_date"))
    if explicit:
        return explicit
    paid_at = parse_provider_datetime(data.get("paid_at")) or parse_provider_datetime(data.get("paidAt")) or parse_provider_datetime(data.get("createdAt")) or now_utc()
    return add_interval(paid_at, interval)


def event_amount(data: dict) -> int | None:
    for value in (data.get("amount"), _plan_info(data).get("amount")):
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            continue
    return None


def event_currency(data: dict) -> str | None:
    value = data.get("currency") or _plan_info(data).get("currency")
    return str(value).upper() if value else None


SUCCESS_STATUSES = {"success", "successful", "paid", "active", "complete", "completed"}
FAILED_STATUSES = {"failed", "past_due", "attention"}


def classify_event(event_name: str, data: dict) -> str:
    """Return success | failed | not_renew | disable | ignore."""
    status = str(data.get("status") or "").lower()
    if event_name == "charge.success":
        return "success" if not status or status == "success" else "ignore"
    if event_name == "subscription.create":
        return "success" if not status or status in SUCCESS_STATUSES else "ignore"
    if event_name in {"invoice.update", "invoice.create", "invoice.payment_succeeded"}:
        if data.get("paid") is True or status in {"success", "paid"}:
            return "success"
        if status in FAILED_STATUSES:
            return "failed"
        return "ignore"
    if event_name in {"charge.failed", "invoice.payment_failed"}:
        return "failed"
    if event_name in {"subscription.not_renew", "subscription.not_renewing"}:
        return "not_renew"
    if event_name == "subscription.disable":
        return "disable"
    return "ignore"


async def ensure_pro_entitlement(db, user_id: str, expires_at: datetime | None, source: str = "paystack") -> Entitlement:
    """Activate (or extend) the user's Pro entitlement, migrating a legacy twual_plus row."""
    rows = list((await db.scalars(select(Entitlement).where(Entitlement.user_id == user_id, Entitlement.code.in_(PRO_CODES)))).all())
    entitlement = next((row for row in rows if row.code == PRO_CODE), None) or (rows[0] if rows else None)
    grace_end = expires_at + RENEWAL_GRACE if expires_at else None
    if not entitlement:
        entitlement = Entitlement(user_id=user_id, code=PRO_CODE, source=source, status="active", expires_at=grace_end)
        db.add(entitlement)
        return entitlement
    entitlement.code = PRO_CODE
    entitlement.source = source
    current = as_utc(entitlement.expires_at)
    if entitlement.status == "active" and current and grace_end and current > grace_end:
        grace_end = current  # never shorten paid time (out-of-order events)
    entitlement.status = "active"
    entitlement.expires_at = grace_end
    return entitlement


# Kept for any caller of the old name.
ensure_plus_entitlement = ensure_pro_entitlement


async def _upsert_payment(db, *, reference: str, values: dict) -> BillingPayment:
    """Insert or update a BillingPayment by its unique reference, tolerating a concurrent insert."""
    payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == reference))
    if payment is None:
        try:
            async with db.begin_nested():
                payment = BillingPayment(reference=reference, **values)
                db.add(payment)
                await db.flush()
            return payment
        except IntegrityError:
            payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == reference))
            if payment is None:
                raise
    if payment.status == "success" and values.get("status") != "success":
        return payment  # a later failure report never overwrites a confirmed payment
    for key, value in values.items():
        if key in {"user_id", "checkout_session_id"} and getattr(payment, key):
            continue
        if value is not None:
            setattr(payment, key, value)
    return payment


@dataclass
class EventContext:
    user_id: str | None
    checkout: BillingCheckoutSession | None
    subscription: Subscription | None
    plan_price: Price | None  # the catalogue price whose plan code (of this provider) the event carries

    @property
    def plan_matched(self) -> bool:
        return self.plan_price is not None


async def expected_price(db, ctx: EventContext, known_subscription: bool) -> Price:
    """The price a success event must pay: checkout, else event plan code, else subscription."""
    if ctx.checkout:
        return await find_price(db, ctx.checkout.billing_interval, ctx.checkout.currency)
    if ctx.plan_price:
        return ctx.plan_price
    if known_subscription and ctx.subscription:
        return await find_price(db, ctx.subscription.billing_interval, ctx.subscription.currency)
    return await find_price(db, "month", REQUIRED_CURRENCY)


async def _resolve(db, data: dict, provider: str = "paystack") -> EventContext:
    reference = str(data.get("reference")) if data.get("reference") else None
    nested_tx = data.get("transaction") if isinstance(data.get("transaction"), dict) else {}
    if not reference and nested_tx.get("reference"):
        reference = str(nested_tx["reference"])
    checkout = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference)) if reference else None
    if checkout and (checkout.plan_code not in PRO_CODES or (checkout.provider or "paystack") != provider):
        checkout = None  # one provider's event never redeems the other provider's checkout
    subscription_code = provider_subscription_code(data)
    subscription = await db.scalar(select(Subscription).where(Subscription.provider_subscription_ref == subscription_code, Subscription.provider == provider)) if subscription_code else None
    customer = _customer(data)
    customer_code = str(customer.get("customer_code")) if customer.get("customer_code") else None

    user_id: str | None = checkout.user_id if checkout else None
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    if not user_id and metadata.get("user_id"):
        candidate = await db.get(User, str(metadata["user_id"]))
        user_id = candidate.id if candidate else None
    if not user_id and subscription:
        user_id = subscription.user_id
    if not user_id and customer_code:
        by_customer = await db.scalar(select(Subscription).where(Subscription.provider_customer_ref == customer_code, Subscription.provider == provider).order_by(Subscription.created_at.desc()))
        user_id = by_customer.user_id if by_customer else None
    if not user_id and customer.get("email"):
        by_email = await db.scalar(select(User).where(func.lower(User.email) == str(customer["email"]).lower()))
        user_id = by_email.id if by_email else None
    if not subscription and user_id:
        subscription = await latest_pro_subscription(db, user_id, provider)

    plan_price = await price_for_plan_code(db, _plan_info(data).get("plan_code"), provider)
    return EventContext(user_id=user_id, checkout=checkout, subscription=subscription if subscription and subscription.plan_code in PRO_CODES else None, plan_price=plan_price)


async def apply_provider_event(db, event_name: str, payload: dict, provider: str = "paystack") -> str:
    """Project one provider event onto local billing state. Returns a short outcome code.

    ``payload`` is Paystack-shaped (``{"event", "data"}``); Flutterwave events arrive here
    already verified and translated by ``flutterwave.normalise_webhook``.
    """
    data = payload.get("data", {}) or {}
    if not isinstance(data, dict):
        return "ignored_malformed"
    kind = classify_event(event_name, data)
    if kind == "ignore":
        return "ignored_event"
    ctx = await _resolve(db, data, provider)
    if not ctx.user_id:
        logger.warning("billing_event_unresolved", extra={"event": event_name})
        return "ignored_unknown_user"
    settings = get_settings()
    reference = str(data.get("reference")) if data.get("reference") else None
    subscription_code = provider_subscription_code(data)
    customer = _customer(data)
    known_subscription = bool(ctx.subscription and subscription_code and ctx.subscription.provider_subscription_ref == subscription_code)

    if kind == "success":
        if not (ctx.checkout or known_subscription or ctx.plan_matched):
            return "ignored_unmatched"
        try:
            price = await expected_price(db, ctx, known_subscription)
        except LookupError:
            return "ignored_unmatched"
        amount = event_amount(data)
        currency = event_currency(data)
        minimum = max(price.amount_minor, ctx.checkout.amount if ctx.checkout else 0)
        if amount is None or amount < minimum or currency != price.currency:
            logger.warning("billing_event_amount_rejected", extra={"event": event_name, "amount": amount, "currency": currency})
            if reference and event_name == "charge.success":
                await _upsert_payment(db, reference=reference, values={"provider": provider, "user_id": ctx.user_id, "checkout_session_id": ctx.checkout.id if ctx.checkout else None, "amount": amount or 0, "currency": currency or "", "status": "rejected", "provider_payload": payload})
            return "ignored_amount"
        subscription = ctx.subscription
        if not subscription:
            subscription = Subscription(user_id=ctx.user_id, plan_code=PRO_CODE, status="active", provider=provider)
            db.add(subscription)
            await db.flush()
        # The period comes from our price, never from an interval in the event payload.
        period_end = event_period_end(data, price.paystack_interval)
        current_end = as_utc(subscription.current_period_end)
        subscription.plan_code = PRO_CODE
        subscription.provider = provider
        subscription.billing_interval = price.interval
        subscription.currency = price.currency
        subscription.status = "active"
        subscription.last_payment_status = "success"
        subscription.cancel_at_period_end = False
        subscription.cancelled_at = None
        if subscription_code:
            subscription.provider_subscription_ref = subscription_code
        nested_subscription = data.get("subscription") if isinstance(data.get("subscription"), dict) else {}
        token = data.get("email_token") or nested_subscription.get("email_token")
        if token:
            subscription.provider_subscription_token = str(token)
        if customer.get("customer_code"):
            subscription.provider_customer_ref = str(customer["customer_code"])
        subscription.current_period_end = max(period_end, current_end) if current_end else period_end
        if ctx.checkout:
            ctx.checkout.status = "paid"
        await ensure_pro_entitlement(db, ctx.user_id, subscription.current_period_end, provider)
        if reference and event_name in {"charge.success", "invoice.update", "invoice.payment_succeeded"}:
            await _upsert_payment(db, reference=reference, values={
                "provider": provider, "user_id": ctx.user_id, "checkout_session_id": ctx.checkout.id if ctx.checkout else None,
                "subscription_id": subscription.id, "amount": amount, "currency": currency,
                "channel": data.get("channel"), "status": "success",
                "paid_at": parse_provider_datetime(data.get("paid_at")) or parse_provider_datetime(data.get("paidAt")),
                "provider_transaction_id": str(data.get("id")) if data.get("id") else None, "provider_payload": payload,
            })
        return "granted"

    if kind == "failed":
        if ctx.subscription:
            ctx.subscription.last_payment_status = "failed"
        if ctx.checkout and ctx.checkout.status == "pending":
            ctx.checkout.status = "failed"
        if reference and (ctx.checkout or ctx.subscription):
            await _upsert_payment(db, reference=reference, values={
                "provider": provider, "user_id": ctx.user_id, "checkout_session_id": ctx.checkout.id if ctx.checkout else None,
                "subscription_id": ctx.subscription.id if ctx.subscription else None,
                "amount": event_amount(data) or (ctx.checkout.amount if ctx.checkout else 0),
                "currency": event_currency(data) or settings.paystack_currency, "status": "failed", "provider_payload": payload,
            })
        return "recorded_failure"

    if not ctx.subscription:
        return "ignored_unknown_subscription"
    if subscription_code and ctx.subscription.provider_subscription_ref and ctx.subscription.provider_subscription_ref != subscription_code:
        return "ignored_unknown_subscription"  # an old subscription's event never stops the current one
    if kind == "not_renew":
        ctx.subscription.status = "non_renewing"
        ctx.subscription.cancel_at_period_end = True
        return "non_renewing"
    # disable: keep access until the paid period ends, then it lapses naturally.
    ctx.subscription.status = "cancelled"
    ctx.subscription.cancelled_at = now_utc()
    ctx.subscription.cancel_at_period_end = True
    period_end = as_utc(ctx.subscription.current_period_end)
    rows = await db.scalars(select(Entitlement).where(Entitlement.user_id == ctx.subscription.user_id, Entitlement.code.in_(PRO_CODES), Entitlement.status == "active"))
    for entitlement in rows.all():
        if period_end and period_end > now_utc():
            entitlement.expires_at = period_end
        else:
            entitlement.status = "inactive"
    return "cancelled"


class PendingProviderState(Exception):
    """The provider says the charge is not final yet; keep the event and try again later."""


# A non-final charge stops being retried after this long (abandoned checkouts never settle).
PENDING_EVENT_MAX_AGE = timedelta(days=2)


async def apply_stored_event(db, event: PaymentEvent) -> str:
    """Apply a persisted webhook event for its provider.

    Flutterwave events are verified with Flutterwave's API first (the API being down raises, so
    the event stays unprocessed and the sweep retries it). Raises PendingProviderState while a
    charge is not final.
    """
    provider = (event.provider or "paystack").lower()
    if provider != "flutterwave":
        return await apply_provider_event(db, event.event_type, event.payload or {}, provider="paystack")
    from .flutterwave import normalise_webhook

    result = await normalise_webhook(event.payload or {})
    if result.pending:
        created = as_utc(event.created_at)
        if created and now_utc() - created > PENDING_EVENT_MAX_AGE:
            return "ignored_pending_expired"
        raise PendingProviderState(result.reason)
    if not result.event:
        logger.info("flutterwave_event_ignored", extra={"reason": result.reason})
        return f"ignored_{result.reason or 'event'}"
    return await apply_provider_event(db, result.event, {"event": result.event, "data": result.data}, provider="flutterwave")


def verification_event(result: dict) -> tuple[str | None, str]:
    """Map a Paystack verify response to (event name | None, provider status)."""
    status = str(result.get("status") or "unknown").lower()
    if status == "success":
        return "charge.success", status
    if status == "failed":
        return "charge.failed", status
    return None, status  # abandoned, ongoing, pending, reversed...: stays pending locally


def webhook_event_id(payload: dict, body: bytes) -> str:
    """Idempotency key derived from the signed body (never from an unsigned header)."""
    import hashlib

    event_name = str(payload.get("event") or "unknown")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    identifier = data.get("id") or data.get("reference") or data.get("subscription_code") or data.get("invoice_code")
    if not identifier:
        return f"{event_name}:sha256:{hashlib.sha256(body).hexdigest()}"
    status = str(data.get("status") or "")
    return f"{event_name}:{identifier}" + (f":{status}" if status else "")


async def process_payment_event_by_id(event_id: str) -> None:
    """Process a persisted event in a fresh session (safe for background work)."""
    async with SessionLocal() as db:
        event = await db.get(PaymentEvent, event_id)
        if not event or event.processed:
            return
        try:
            await apply_stored_event(db, event)
        except PendingProviderState:
            await db.rollback()
            return  # not final yet: the sweep tries again
        except Exception:
            await db.rollback()
            logger.exception("billing_event_processing_failed", extra={"event_id": event_id})
            return  # left unprocessed for reprocess_unprocessed_events
        event.processed = True
        await db.commit()


async def reprocess_unprocessed_events(db, *, older_than_seconds: int = 60, limit: int = 200) -> dict[str, int]:
    """Retry webhook events whose processing failed or never ran. Safe to run concurrently.

    Each event is applied inside its own savepoint, so one bad event does not block the rest.
    Returns counts: {"processed": n, "failed": m, "pending": p}.
    """
    cutoff = now_utc() - timedelta(seconds=older_than_seconds)
    query = select(PaymentEvent).where(PaymentEvent.processed.is_(False)).order_by(PaymentEvent.created_at.asc()).limit(limit).with_for_update(skip_locked=True)
    events = list((await db.scalars(query)).all())
    processed = failed = pending = 0
    for event in events:
        created = as_utc(event.created_at)
        if created and created > cutoff:
            continue
        try:
            async with db.begin_nested():
                await apply_stored_event(db, event)
                event.processed = True
            processed += 1
        except PendingProviderState:
            pending += 1
        except Exception:
            logger.exception("billing_event_reprocess_failed", extra={"event_id": event.id})
            failed += 1
    await db.commit()
    return {"processed": processed, "failed": failed, "pending": pending}


async def verify_and_apply_charge(db, payload: dict, provider: str = "paystack") -> str:
    """Apply a Paystack verify response, mapping only final statuses."""
    data = payload.get("data", payload) or {}
    event_name, _ = verification_event(data)
    if not event_name:
        return "pending"
    return await apply_provider_event(db, event_name, {"event": event_name, "data": data}, provider=provider)
