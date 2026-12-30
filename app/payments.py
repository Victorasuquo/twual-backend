"""Payment providers: which ones are on, the checkout order, and failover.

Two providers can take Twual Pro payments: Paystack and Flutterwave. ``PAYMENT_PROVIDERS`` lists
them in preference order. A provider takes new checkouts when it is listed AND its secret key is
set. Webhooks, renewals, verification and cancellation work for every provider whose secret key
is set, listed or not, so subscriptions made with one provider keep renewing after the order
changes.

Failover: checkout tries the providers in order and moves to the next on any failure (network,
timeout, 5xx, 429 or a rejected request), so one provider being down never blocks checkout.
A per-process circuit breaker counts consecutive failures; at ``PAYMENT_FAILOVER_THRESHOLD`` the
provider is tried last for ``PAYMENT_FAILOVER_COOLDOWN_SECONDS``, then gets a fresh chance. A
tripped provider is still tried when every other provider has failed too.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from .config import PAYMENT_PROVIDER_NAMES, get_settings, payment_provider_order
from .providers import FlutterwaveProvider, PaystackProvider, ProviderError

logger = logging.getLogger("twual.billing.payments")

PAYSTACK = "paystack"
FLUTTERWAVE = "flutterwave"
LABELS = {PAYSTACK: "Paystack", FLUTTERWAVE: "Flutterwave"}


def provider_configured(name: str) -> bool:
    settings = get_settings()
    if name == PAYSTACK:
        return bool(settings.paystack_secret_key)
    if name == FLUTTERWAVE:
        return bool(settings.flutterwave_secret_key)
    return False


def checkout_providers() -> list[str]:
    """Listed and configured providers, in preference order.

    With no provider configured at all (local development) Paystack stays the default, so
    checkout behaves as it did before Flutterwave existed.
    """
    order = payment_provider_order(get_settings())
    enabled = [name for name in order if provider_configured(name)]
    if not enabled and not any(provider_configured(name) for name in PAYMENT_PROVIDER_NAMES):
        return [PAYSTACK]
    return enabled


def client_for(name: str | None):
    name = (name or PAYSTACK).lower()
    if name == FLUTTERWAVE:
        return FlutterwaveProvider()
    return PaystackProvider()


def label(name: str | None) -> str:
    return LABELS.get((name or PAYSTACK).lower(), "the payment provider")


def callback_url(name: str) -> str:
    settings = get_settings()
    default = f"{settings.frontend_url.rstrip('/')}/app/billing/result"
    if name == FLUTTERWAVE:
        return settings.flutterwave_callback_url or default
    return settings.paystack_callback_url or default


def environment(name: str) -> str:
    settings = get_settings()
    key = settings.paystack_secret_key if name == PAYSTACK else settings.flutterwave_secret_key
    if not key:
        return "not_configured"
    if name == PAYSTACK:
        return "live" if key.startswith("sk_live") else "test"
    return "test" if "TEST" in key.upper() else "live"


@dataclass
class _Health:
    failures: int = 0
    open_until: float = 0.0
    last_error: str | None = None
    last_failure_at: float | None = None
    last_success_at: float | None = None


class CircuitBreaker:
    """Consecutive-failure breaker, one per process (each API task learns independently)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, _Health] = {}

    def _get(self, name: str) -> _Health:
        return self._state.setdefault(name, _Health())

    def is_open(self, name: str, now: float | None = None) -> bool:
        with self._lock:
            return self._get(name).open_until > (now or time.monotonic())

    def record_failure(self, name: str, error: str) -> None:
        settings = get_settings()
        with self._lock:
            health = self._get(name)
            health.failures += 1
            health.last_error = error[:300]
            health.last_failure_at = time.time()
            if health.failures >= max(1, settings.payment_failover_threshold):
                health.open_until = time.monotonic() + max(1, settings.payment_failover_cooldown_seconds)
                logger.warning("payment_provider_circuit_open", extra={"provider": name, "failures": health.failures})

    def record_success(self, name: str) -> None:
        with self._lock:
            health = self._get(name)
            health.failures = 0
            health.open_until = 0.0
            health.last_success_at = time.time()

    def ordered(self, names: list[str]) -> list[str]:
        """Healthy providers first (keeping preference order), tripped ones last."""
        now = time.monotonic()
        return [name for name in names if not self.is_open(name, now)] + [name for name in names if self.is_open(name, now)]

    def snapshot(self, name: str) -> dict:
        with self._lock:
            health = self._get(name)
            return {
                "circuit_open": health.open_until > time.monotonic(),
                "consecutive_failures": health.failures,
                "last_error": health.last_error,
                "last_failure_at": health.last_failure_at,
                "last_success_at": health.last_success_at,
            }

    def reset(self) -> None:
        with self._lock:
            self._state.clear()


breaker = CircuitBreaker()


class ReferenceMismatch(Exception):
    """The provider returned a transaction for a different reference."""


async def verify_reference(provider: str, reference: str) -> tuple[str | None, dict, str, str | None]:
    """Ask the provider about one of our checkout references.

    Returns (internal event name or None while not final, internal event data, provider status,
    provider transaction id). Flutterwave having no transaction yet (the Runner closed the page)
    reads as pending rather than an error. Provider outages raise ProviderError.
    """
    if (provider or PAYSTACK) == FLUTTERWAVE:
        from .flutterwave import from_transaction

        client = FlutterwaveProvider()
        try:
            tx = await client.verify_by_reference(reference)
        except ProviderError as exc:
            if exc.retryable:
                raise
            return None, {}, "not_found", None
        if str(tx.get("tx_ref") or "") != reference:
            raise ReferenceMismatch(reference)
        result = await from_transaction(client, tx, strict=False)
        return result.event, result.data, str(tx.get("status") or "unknown").lower(), str(tx.get("id")) if tx.get("id") is not None else None
    from .billing import verification_event

    result = await PaystackProvider().verify_transaction(reference)
    if str(result.get("reference") or reference) != reference:
        raise ReferenceMismatch(reference)
    event_name, status = verification_event(result)
    return event_name, result, status, str(result.get("id")) if result.get("id") is not None else None


# Intervals each provider may report for our two billing intervals.
_PROVIDER_INTERVALS = {
    PAYSTACK: {"month": {"monthly"}, "year": {"annually", "yearly"}},
    FLUTTERWAVE: {"month": {"monthly"}, "year": {"yearly", "annually"}},
}


def _plan_problems(provider: str, price, plan: dict) -> tuple[dict, list[str]]:
    from .flutterwave import to_minor

    if provider == PAYSTACK:
        amount = plan.get("amount")
        found_amount = int(amount) if isinstance(amount, (int, float)) or str(amount).isdigit() else None
        inactive = bool(plan.get("is_deleted") or plan.get("is_archived"))
    else:
        found_amount = to_minor(plan.get("amount"))
        inactive = str(plan.get("status") or "active").lower() not in {"active"}
    found = {
        "name": plan.get("name"),
        "amount_minor": found_amount,
        "currency": str(plan.get("currency") or "").upper() or None,
        "interval": str(plan.get("interval") or "").lower() or None,
        "active": not inactive,
    }
    problems: list[str] = []
    if found["amount_minor"] != price.amount_minor:
        from .billing import format_minor

        shown = format_minor(found["amount_minor"], price.currency) if found["amount_minor"] is not None else "missing"
        problems.append(f"amount is {shown} but Twual charges {format_minor(price.amount_minor, price.currency)}")
    if found["currency"] != price.currency:
        problems.append(f"currency is {found['currency']} but should be {price.currency}")
    if found["interval"] not in _PROVIDER_INTERVALS[provider][price.interval]:
        problems.append(f"interval is {found['interval']} but should be {min(_PROVIDER_INTERVALS[provider][price.interval])}")
    if inactive:
        problems.append("plan is not active")
    return found, problems


async def check_plans(db) -> list[dict]:
    """Fetch every configured plan from its provider and compare it with Twual's catalogue.

    A plan with the wrong amount, currency or interval would charge Runners the wrong price or
    have its renewals rejected, so this is the check to run after creating plans.
    """
    from .billing import pro_prices

    rows: list[dict] = []
    for price in await pro_prices(db):
        for provider in PAYMENT_PROVIDER_NAMES:
            plan_id = price.plan_for(provider)
            row = {"provider": provider, "interval": price.interval, "currency": price.currency, "plan": plan_id, "expected_amount_minor": price.amount_minor}
            if not provider_configured(provider):
                rows.append(row | {"status": "provider_not_configured", "ok": True, "problems": []})
                continue
            if not plan_id:
                optional = price.currency == "USD"
                rows.append(row | {"status": "not_set", "ok": optional, "problems": [] if optional else ["plan is not set"]})
                continue
            try:
                plan = await client_for(provider).fetch_plan(plan_id)
            except (ProviderError, ValueError) as exc:
                rows.append(row | {"status": "error", "ok": False, "problems": [f"could not fetch the plan: {str(exc)[:200]}"]})
                continue
            found, problems = _plan_problems(provider, price, plan)
            rows.append(row | {"status": "checked", "found": found, "ok": not problems, "problems": problems})
    return rows
