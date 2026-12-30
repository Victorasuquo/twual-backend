import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..billing import (
    FREE_CODE,
    PRO_AI_CODE,
    PRO_AI_DISPLAY_NAME,
    PRO_AI_FEATURES,
    PRO_AI_USD_MONTHLY_CENTS,
    PRO_CODE,
    PRO_CODES,
    PlanDefinition,
    Price,
    active_pro_entitlement,
    apply_provider_event,
    entitlement_is_current,
    find_price,
    format_minor,
    free_plan,
    latest_pro_subscription,
    pro_plan,
    pro_prices,
    process_payment_event_by_id,
    webhook_event_id,
)
from ..config import get_settings
from ..db import get_db
from ..dependencies import current_user
from ..flutterwave import webhook_event_id as flutterwave_event_id
from ..models import (
    BillingCheckoutSession,
    BillingPayment,
    Entitlement,
    PaymentEvent,
    Subscription,
    User,
)
from ..payments import (
    FLUTTERWAVE,
    PAYSTACK,
    ReferenceMismatch,
    breaker,
    callback_url,
    client_for,
    label,
    verify_reference,
)
from ..providers import ProviderError, verify_flutterwave_hash, verify_paystack_signature
from ..quota import quota_status
from ..schemas import (
    BillingCheckoutRequest,
    BillingCheckoutResponse,
    BillingCheckoutStatusResponse,
    BillingPaymentResponse,
    BillingPlanResponse,
    BillingPriceResponse,
    BillingSummaryResponse,
    SubscriptionResponse,
)
from .common import is_expired

router = APIRouter()
logger = logging.getLogger("twual.billing")
# Real provider webhooks are a few KB; anything far larger is refused before parsing.
MAX_WEBHOOK_BYTES = 256 * 1024


async def _webhook_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payment webhook body is too large")
    body = await request.body()
    if len(body) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payment webhook body is too large")
    return body


def price_response(price: Price, monthly_for_currency: int | None = None, available: bool | None = None) -> BillingPriceResponse:
    months = 12 if price.interval == "year" else 1
    equivalent = round(price.amount_minor / months)
    savings = 0
    if price.interval == "year" and monthly_for_currency:
        savings = max(0, round((1 - price.amount_minor / (monthly_for_currency * 12)) * 100))
    return BillingPriceResponse(
        interval=price.interval, currency=price.currency, amount_minor=price.amount_minor,
        display_amount=format_minor(price.amount_minor, price.currency),
        monthly_equivalent_minor=equivalent, monthly_equivalent_display=format_minor(equivalent, price.currency),
        savings_percent=savings, available=price.available if available is None else available,
    )


def catalogue_responses(prices: list[Price]) -> list[BillingPriceResponse]:
    monthly = {price.currency: price.amount_minor for price in prices if price.interval == "month"}
    return [price_response(price, monthly.get(price.currency)) for price in prices]


def plan_response(plan: PlanDefinition, configured: bool | None = None, prices: list[Price] | None = None) -> BillingPlanResponse:
    settings = get_settings()
    if configured is None:
        configured = plan.code == FREE_CODE or bool(settings.paystack_secret_key and plan.paystack_plan_code) or bool(settings.flutterwave_secret_key and prices and any(FLUTTERWAVE in price.providers for price in prices))
    price_rows: list[BillingPriceResponse] = []
    if plan.code == FREE_CODE:
        price_rows = [price_response(Price(FREE_CODE, interval, currency, 0, None, True)) for currency in ("NGN", "USD") for interval in ("month", "year")]
    elif prices:
        price_rows = catalogue_responses(prices)
    return BillingPlanResponse(
        code=plan.code, display_name=plan.display_name, price_minor=plan.price_minor, currency=plan.currency,
        interval=plan.interval, features=plan.features, active=plan.active, paystack_configured=configured,
        available=plan.active and (plan.code == FREE_CODE or any(row.available for row in price_rows)),
        tagline="Start free, every category" if plan.code == FREE_CODE else "Unlimited opportunities, every day",
        prices=price_rows,
    )


def pro_ai_response() -> BillingPlanResponse:
    usd = Price(PRO_AI_CODE, "month", "USD", PRO_AI_USD_MONTHLY_CENTS, None, False)
    return BillingPlanResponse(
        code=PRO_AI_CODE, display_name=PRO_AI_DISPLAY_NAME, price_minor=PRO_AI_USD_MONTHLY_CENTS, currency="USD",
        interval="monthly", features=list(PRO_AI_FEATURES), active=False, paystack_configured=False,
        available=False, coming_soon=True, tagline="AI that helps you apply. Naira pricing at launch.",
        prices=[price_response(usd, available=False)],
    )


@router.get("/billing/plans", response_model=list[BillingPlanResponse])
async def billing_plans(db: AsyncSession = Depends(get_db)) -> list[BillingPlanResponse]:
    """Free, Twual Pro (four prices: month/year x NGN/USD, each with availability) and the
    coming-soon Twual Pro AI (never purchasable)."""
    pro = await pro_plan(db)
    plans = [plan_response(free_plan())]
    if pro.active:
        plans.append(plan_response(pro, prices=await pro_prices(db)))
    plans.append(pro_ai_response())
    return plans


@router.get("/me/quota")
async def my_quota(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    """{plan: free|pro, limit: int|null, used, remaining: int|null, resets_at} for today (Africa/Lagos)."""
    return (await quota_status(db, user)).as_dict()


@router.post("/billing/checkout", response_model=BillingCheckoutResponse)
async def billing_checkout(payload: BillingCheckoutRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutResponse:
    requested = payload.requested_plan
    if requested == PRO_AI_CODE:
        raise HTTPException(status_code=409, detail="Twual Pro AI is coming soon and cannot be bought yet")
    plan = await pro_plan(db)
    if not plan.active:
        raise HTTPException(status_code=404, detail="Twual Pro is not available right now")
    price = await find_price(db, payload.interval, payload.currency)
    if not price.available:
        raise HTTPException(status_code=409, detail=f"Twual Pro is not available {'yearly' if price.interval == 'year' else 'monthly'} in {price.currency} yet")
    if await active_pro_entitlement(db, user.id):
        raise HTTPException(status_code=409, detail="Twual Pro is already active for this account")
    pending = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user.id, BillingCheckoutSession.plan_code.in_(PRO_CODES), BillingCheckoutSession.status == "pending").order_by(BillingCheckoutSession.created_at.desc()))
    same_price = bool(pending and (pending.billing_interval or "month") == price.interval and (pending.currency or "NGN") == price.currency)
    reusable = bool(pending and same_price and pending.authorization_url and pending.amount >= price.amount_minor and (not pending.expires_at or not is_expired(pending.expires_at)))
    if pending and reusable and (pending.provider or PAYSTACK) in price.providers and not breaker.is_open(pending.provider or PAYSTACK):
        return BillingCheckoutResponse(reference=pending.reference, authorization_url=pending.authorization_url, checkout_session_id=pending.id, status=pending.status, provider=pending.provider or PAYSTACK)

    # Failover: try each provider that can sell this price, healthy ones first. Each attempt is
    # its own checkout session (and reference), so a late webhook for a failed attempt can never
    # redeem the one that succeeded.
    attempts: list[str] = []
    for provider in breaker.ordered(list(price.providers)):
        reference = f"twual_{secrets.token_urlsafe(18)}"
        session = BillingCheckoutSession(user_id=user.id, plan_code=PRO_CODE, provider=provider, reference=reference, amount=price.amount_minor, currency=price.currency, billing_interval=price.interval, status="pending", expires_at=datetime.now(timezone.utc) + timedelta(hours=2))
        db.add(session)
        await db.flush()
        metadata = {"user_id": user.id, "product": PRO_CODE, "checkout_session_id": session.id, "interval": price.interval, "currency": price.currency}
        try:
            checkout = await client_for(provider).initialize_transaction(email=user.email, amount=session.amount, currency=session.currency, plan_code=price.plan_for(provider), metadata=metadata, callback_url=callback_url(provider), reference=reference, customer_name=(user.full_name or "").strip()[:100] or None)
            if not checkout.get("authorization_url"):
                raise ProviderError(f"{label(provider)} did not return a checkout URL", provider=provider, retryable=True)
        except Exception as exc:  # noqa: BLE001 - any provider failure fails over to the next one
            session.status = "failed"
            session.provider_response = {"error": str(exc)[:500]}
            # Only outages trip the breaker, so one Runner's rejected request (a 4xx) cannot push
            # a provider to the back of the line for everyone; checkout still fails over.
            if not isinstance(exc, ProviderError) or exc.retryable:
                breaker.record_failure(provider, str(exc))
            attempts.append(provider)
            await db.commit()
            logger.warning("billing_checkout_provider_failed", extra={"provider": provider, "error": str(exc)[:300]})
            continue
        breaker.record_success(provider)
        session.authorization_url = checkout.get("authorization_url")
        session.provider_response = checkout
        subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code.in_(PRO_CODES), Subscription.status == "pending"))
        if not subscription:
            db.add(Subscription(user_id=user.id, plan_code=PRO_CODE, status="pending", provider=provider, billing_interval=price.interval, currency=price.currency))
        else:
            subscription.provider, subscription.billing_interval, subscription.currency = provider, price.interval, price.currency
        await db.commit()
        if attempts:
            logger.warning("billing_checkout_failed_over", extra={"provider": provider, "failed": attempts})
        return BillingCheckoutResponse(reference=reference, authorization_url=session.authorization_url, checkout_session_id=session.id, status=session.status, provider=provider)
    raise HTTPException(status_code=503, detail="Checkout is temporarily unavailable. Please try again in a few minutes.")


@router.get("/billing/summary", response_model=BillingSummaryResponse)
async def billing_summary(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingSummaryResponse:
    pro = await pro_plan(db)
    entitlement = await active_pro_entitlement(db, user.id)
    subscription = await latest_pro_subscription(db, user.id)
    if subscription and subscription.status == "pending":
        live = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code.in_(PRO_CODES), Subscription.status.in_(["active", "non_renewing", "cancelled"])).order_by(Subscription.created_at.desc()))
        subscription = live or subscription
    payment = await db.scalar(select(BillingPayment).where(BillingPayment.user_id == user.id).order_by(BillingPayment.created_at.desc()))
    pending = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user.id, BillingCheckoutSession.status == "pending"))
    pending_active = bool(pending and (not pending.expires_at or not is_expired(pending.expires_at)))
    return BillingSummaryResponse(current_plan=plan_response(pro, prices=await pro_prices(db)) if entitlement else plan_response(free_plan()), subscription=SubscriptionResponse.model_validate(subscription) if subscription else None, entitlement_active=bool(entitlement), pending_checkout=pending_active, latest_payment_status=payment.status if payment else None, next_billing_date=subscription.current_period_end if subscription and entitlement else None)


@router.get("/billing/checkout/{reference}", response_model=BillingCheckoutStatusResponse)
async def billing_checkout_status(reference: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutStatusResponse:
    session = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference, BillingCheckoutSession.user_id == user.id))
    if not session:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == reference, BillingPayment.user_id == user.id))
    subscription = await latest_pro_subscription(db, user.id)
    entitlement = await active_pro_entitlement(db, user.id)
    status = "success" if entitlement and payment and payment.status == "success" else (payment.status if payment else session.status)
    if status == "paid":
        status = "success" if entitlement else "pending"
    if session.expires_at and is_expired(session.expires_at) and status == "pending":
        status = "expired"
    message = f"Payment is being confirmed by {label(session.provider)}." if status == "pending" else ("The amount paid did not match the Twual Pro price. Contact support for help." if status == "rejected" else None)
    return BillingCheckoutStatusResponse(reference=reference, status=status, plan_code=PRO_CODE if session.plan_code in PRO_CODES else session.plan_code, authorization_url=session.authorization_url, payment_status=payment.status if payment else None, subscription_status=subscription.status if subscription else None, entitlement_active=bool(entitlement), message=message, billing_interval=session.billing_interval or "month", currency=session.currency or "NGN", amount=session.amount, provider=session.provider or PAYSTACK)


@router.post("/billing/checkout/{reference}/verify", response_model=BillingCheckoutStatusResponse)
async def verify_billing_checkout(reference: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutStatusResponse:
    session = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference, BillingCheckoutSession.user_id == user.id))
    if not session:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    provider = (session.provider or PAYSTACK).lower()
    try:
        event_name, data, provider_status, transaction_id = await verify_reference(provider, reference)
    except ReferenceMismatch as exc:
        raise HTTPException(status_code=502, detail=f"{label(provider)} returned a different transaction") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"{label(provider)} verification is temporarily unavailable") from exc
    if event_name:
        prefix = "verification" if provider == PAYSTACK else f"verification:{provider}"
        event_id = f"{prefix}:{reference}:{transaction_id or 'unknown'}:{provider_status}"
        event = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == event_id))
        if not event:
            event = PaymentEvent(provider=provider, provider_event_id=event_id, event_type=event_name, payload={"event": event_name, "data": data}, processed=True)
            try:
                async with db.begin_nested():
                    db.add(event)
                    await db.flush()
                await apply_provider_event(db, event_name, event.payload, provider=provider)
                await db.commit()
            except IntegrityError:
                await db.rollback()  # a concurrent verify already applied this result
    return await billing_checkout_status(reference, user, db)


@router.get("/billing/subscription", response_model=list[SubscriptionResponse])
async def subscriptions(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[SubscriptionResponse]:
    result = await db.scalars(select(Subscription).where(Subscription.user_id == user.id).order_by(Subscription.created_at.desc()))
    return [SubscriptionResponse.model_validate(item) for item in result.all()]


@router.get("/billing/payments", response_model=list[BillingPaymentResponse])
async def billing_payments(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[BillingPaymentResponse]:
    result = await db.scalars(select(BillingPayment).where(BillingPayment.user_id == user.id).order_by(BillingPayment.created_at.desc()).limit(100))
    return [BillingPaymentResponse.model_validate(item) for item in result.all()]


@router.post("/billing/subscription/cancel")
async def cancel_billing_subscription(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | bool]:
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code.in_(PRO_CODES), Subscription.status == "active").order_by(Subscription.created_at.desc()))
    if not subscription or not subscription.provider_subscription_ref:
        raise HTTPException(status_code=404, detail="An active subscription was not found")
    provider = subscription.provider or PAYSTACK
    try:
        await client_for(provider).cancel_subscription(subscription.provider_subscription_ref, subscription.provider_subscription_token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"{label(provider)} could not schedule cancellation") from exc
    subscription.status = "non_renewing"
    subscription.cancel_at_period_end = True
    subscription.cancelled_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": subscription.status, "cancel_at_period_end": True}


@router.post("/billing/subscription/resume")
async def resume_billing_subscription(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | bool]:
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code.in_(PRO_CODES), Subscription.status == "non_renewing").order_by(Subscription.created_at.desc()))
    if not subscription or not subscription.provider_subscription_ref:
        raise HTTPException(status_code=404, detail="A non-renewing subscription was not found")
    provider = subscription.provider or PAYSTACK
    try:
        await client_for(provider).enable_subscription(subscription.provider_subscription_ref, subscription.provider_subscription_token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"{label(provider)} could not resume this subscription") from exc
    subscription.status = "active"
    subscription.cancel_at_period_end = False
    subscription.cancelled_at = None
    await db.commit()
    return {"status": subscription.status, "cancel_at_period_end": False}


@router.get("/billing/entitlements")
async def entitlements(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.scalars(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.status == "active"))
    return [{"code": PRO_CODE if item.code in PRO_CODES else item.code, "source": item.source, "expires_at": item.expires_at} for item in result.all() if entitlement_is_current(item)]


@router.post("/billing/paystack/webhook", status_code=202)
async def paystack_webhook(request: Request, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    body = await _webhook_body(request)
    if not verify_paystack_signature(body, request.headers.get("x-paystack-signature")):
        raise HTTPException(status_code=401, detail="Invalid payment signature")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Payment webhook body is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payment webhook body is not an object")
    event_name = str(payload.get("event") or "unknown")
    # The idempotency key comes from the signed body; the unsigned header is never trusted.
    event_id = webhook_event_id(payload, body)
    existing = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == event_id))
    if existing:
        if not existing.processed and get_settings().billing_webhook_processing_enabled:
            background_tasks.add_task(process_payment_event_by_id, existing.id)
        return {"status": "accepted"}
    event = PaymentEvent(provider=PAYSTACK, provider_event_id=event_id, event_type=event_name, payload=payload, processed=False)
    db.add(event)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()  # concurrent duplicate delivery
        return {"status": "accepted"}
    if get_settings().billing_webhook_processing_enabled:
        background_tasks.add_task(process_payment_event_by_id, event.id)
    return {"status": "accepted"}


@router.post("/billing/flutterwave/webhook", status_code=200)
async def flutterwave_webhook(request: Request, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    """Flutterwave webhooks. The verif-hash header admits the event; the event is stored and
    then applied only after Flutterwave's API confirms it (``flutterwave.normalise_webhook``).
    Flutterwave treats anything but HTTP 200 as a failed delivery and retries."""
    if not verify_flutterwave_hash(request.headers.get("verif-hash")):
        raise HTTPException(status_code=401, detail="Invalid payment signature")
    body = await _webhook_body(request)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Payment webhook body is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payment webhook body is not an object")
    event_name = str(payload.get("event") or payload.get("event.type") or "unknown")[:120]
    event_id = flutterwave_event_id(payload, body)
    existing = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == event_id))
    if existing:
        if not existing.processed and get_settings().billing_webhook_processing_enabled:
            background_tasks.add_task(process_payment_event_by_id, existing.id)
        return {"status": "accepted"}
    event = PaymentEvent(provider=FLUTTERWAVE, provider_event_id=event_id, event_type=event_name, payload=payload, processed=False)
    db.add(event)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()  # concurrent duplicate delivery
        return {"status": "accepted"}
    if get_settings().billing_webhook_processing_enabled:
        background_tasks.add_task(process_payment_event_by_id, event.id)
    return {"status": "accepted"}
