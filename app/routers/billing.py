import json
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
from sqlalchemy.ext.asyncio import AsyncSession

from ..billing import apply_provider_event, process_payment_event_by_id
from ..config import get_settings
from ..db import get_db
from ..dependencies import current_user
from ..models import (
    BillingCheckoutSession,
    BillingPayment,
    BillingPlan,
    Entitlement,
    PaymentEvent,
    Subscription,
    User,
)
from ..providers import PaystackProvider, verify_paystack_signature
from ..schemas import (
    BillingCheckoutRequest,
    BillingCheckoutResponse,
    BillingCheckoutStatusResponse,
    BillingPaymentResponse,
    BillingPlanResponse,
    BillingSummaryResponse,
    SubscriptionResponse,
)
from .common import is_expired

router = APIRouter()


@router.get("/billing/plans", response_model=list[BillingPlanResponse])
async def billing_plans(db: AsyncSession = Depends(get_db)) -> list[BillingPlanResponse]:
    settings = get_settings()
    rows = list((await db.scalars(select(BillingPlan).where(BillingPlan.active.is_(True)).order_by(BillingPlan.price_minor.asc()))).all())
    if not rows:
        rows = [BillingPlan(id="plan_free", code="twual_free", display_name="Twual Free", price_minor=0, currency="NGN", interval="monthly", features=["Personalised Line", "Free opportunity discovery", "Locker"], active=True), BillingPlan(id="plan_plus", code="twual_plus", display_name="Twual Plus", price_minor=settings.paystack_plus_amount, currency=settings.paystack_currency, interval="monthly", paystack_plan_code=settings.paystack_plus_plan_code, features=["Everything in Free", "Additional Locker capacity", "Deadline reminders", "Advanced alerts", "Application planning tools"], active=True)]
    return [BillingPlanResponse(code=row.code, display_name=row.display_name, price_minor=row.price_minor, currency=row.currency, interval=row.interval, features=row.features or [], active=row.active, paystack_configured=bool(row.code != "twual_plus" or settings.paystack_secret_key and (row.paystack_plan_code or settings.paystack_plus_plan_code))) for row in rows]


@router.post("/billing/checkout", response_model=BillingCheckoutResponse)
async def billing_checkout(payload: BillingCheckoutRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutResponse:
    settings = get_settings()
    plan = await db.scalar(select(BillingPlan).where(BillingPlan.code == payload.plan_code, BillingPlan.active.is_(True)))
    if not plan:
        plan = BillingPlan(id="plan_plus", code="twual_plus", display_name="Twual Plus", price_minor=settings.paystack_plus_amount, currency=settings.paystack_currency, interval="monthly", paystack_plan_code=settings.paystack_plus_plan_code, features=[])
    active = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code == payload.plan_code, Subscription.status.in_(["active", "non_renewing"])).order_by(Subscription.created_at.desc()))
    if active and (not active.current_period_end or not is_expired(active.current_period_end)):
        raise HTTPException(status_code=409, detail="Twual Plus is already active for this account")
    pending = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user.id, BillingCheckoutSession.plan_code == payload.plan_code, BillingCheckoutSession.status == "pending").order_by(BillingCheckoutSession.created_at.desc()))
    if pending and pending.authorization_url and (not pending.expires_at or not is_expired(pending.expires_at)):
        return BillingCheckoutResponse(reference=pending.reference, authorization_url=pending.authorization_url, checkout_session_id=pending.id, status=pending.status)

    reference = f"twual_{secrets.token_urlsafe(18)}"
    session = BillingCheckoutSession(user_id=user.id, plan_code=plan.code, reference=reference, amount=plan.price_minor or settings.paystack_plus_amount, currency=plan.currency, status="pending", expires_at=datetime.now(timezone.utc) + timedelta(hours=2))
    db.add(session)
    await db.flush()
    try:
        checkout = await PaystackProvider().initialize_transaction(email=user.email, amount=session.amount, currency=session.currency, plan_code=plan.paystack_plan_code or settings.paystack_plus_plan_code, metadata={"user_id": user.id, "product": "twual_plus", "checkout_session_id": session.id}, callback_url=settings.paystack_callback_url or f"{settings.frontend_url.rstrip('/')}/app/billing/result", reference=reference)
    except Exception as exc:
        session.status = "failed"
        session.provider_response = {"error": str(exc)}
        await db.commit()
        raise HTTPException(status_code=503, detail="Paystack checkout is temporarily unavailable") from exc
    session.authorization_url = checkout.get("authorization_url")
    session.provider_response = checkout
    subscription = Subscription(user_id=user.id, plan_code=plan.code, status="pending")
    db.add(subscription)
    await db.commit()
    if not session.authorization_url:
        raise HTTPException(status_code=503, detail="Paystack did not return a checkout URL")
    return BillingCheckoutResponse(reference=reference, authorization_url=session.authorization_url, checkout_session_id=session.id, status=session.status)


@router.get("/billing/summary", response_model=BillingSummaryResponse)
async def billing_summary(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingSummaryResponse:
    settings = get_settings()
    plan = await db.scalar(select(BillingPlan).where(BillingPlan.code == "twual_plus"))
    plus = BillingPlanResponse(code="twual_plus", display_name="Twual Plus", price_minor=plan.price_minor if plan else settings.paystack_plus_amount, currency=plan.currency if plan else settings.paystack_currency, interval=plan.interval if plan else "monthly", features=(plan.features if plan else ["Additional Locker capacity", "Deadline reminders", "Advanced alerts", "Application planning tools"]), active=True, paystack_configured=bool(settings.paystack_secret_key and (settings.paystack_plus_plan_code or (plan and plan.paystack_plan_code))))
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code == "twual_plus").order_by(Subscription.created_at.desc()))
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.code == "twual_plus", Entitlement.status == "active"))
    payment = await db.scalar(select(BillingPayment).where(BillingPayment.user_id == user.id).order_by(BillingPayment.created_at.desc()))
    pending = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user.id, BillingCheckoutSession.status == "pending"))
    return BillingSummaryResponse(current_plan=plus if entitlement else BillingPlanResponse(code="twual_free", display_name="Twual Free", price_minor=0, currency="NGN", interval="monthly", features=["Personalised Line", "Free opportunity discovery", "Locker"], active=True), subscription=SubscriptionResponse.model_validate(subscription) if subscription else None, entitlement_active=bool(entitlement), pending_checkout=bool(pending), latest_payment_status=payment.status if payment else None, next_billing_date=subscription.current_period_end if subscription else None)


@router.get("/billing/checkout/{reference}", response_model=BillingCheckoutStatusResponse)
async def billing_checkout_status(reference: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutStatusResponse:
    session = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference, BillingCheckoutSession.user_id == user.id))
    if not session:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == reference, BillingPayment.user_id == user.id))
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code == session.plan_code).order_by(Subscription.created_at.desc()))
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.code == "twual_plus", Entitlement.status == "active"))
    status = "success" if entitlement and payment and payment.status == "success" else (payment.status if payment else session.status)
    if session.expires_at and is_expired(session.expires_at) and status == "pending":
        status = "expired"
    return BillingCheckoutStatusResponse(reference=reference, status=status, plan_code=session.plan_code, authorization_url=session.authorization_url, payment_status=payment.status if payment else None, subscription_status=subscription.status if subscription else None, entitlement_active=bool(entitlement), message="Payment is being confirmed by Paystack." if status == "pending" else None)


@router.post("/billing/checkout/{reference}/verify", response_model=BillingCheckoutStatusResponse)
async def verify_billing_checkout(reference: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutStatusResponse:
    session = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference, BillingCheckoutSession.user_id == user.id))
    if not session:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    try:
        result = await PaystackProvider().verify_transaction(reference)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack verification is temporarily unavailable") from exc
    event_id = f"verification:{reference}:{result.get('id') or result.get('status', 'unknown')}"
    event = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == event_id))
    if not event:
        event = PaymentEvent(provider_event_id=event_id, event_type="charge.success" if str(result.get("status", "")).lower() == "success" else "charge.failed", payload={"event": "charge.success", "data": result}, processed=True)
        db.add(event)
        await apply_provider_event(db, event.event_type, event.payload)
        await db.commit()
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
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.status == "active").order_by(Subscription.created_at.desc()))
    if not subscription or not subscription.provider_subscription_ref:
        raise HTTPException(status_code=404, detail="An active Paystack subscription was not found")
    try:
        await PaystackProvider().cancel_subscription(subscription.provider_subscription_ref, subscription.provider_subscription_token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack could not schedule cancellation") from exc
    subscription.status = "non_renewing"
    subscription.cancel_at_period_end = True
    subscription.cancelled_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": subscription.status, "cancel_at_period_end": True}


@router.post("/billing/subscription/resume")
async def resume_billing_subscription(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | bool]:
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.status == "non_renewing").order_by(Subscription.created_at.desc()))
    if not subscription or not subscription.provider_subscription_ref:
        raise HTTPException(status_code=404, detail="A non-renewing Paystack subscription was not found")
    try:
        await PaystackProvider().enable_subscription(subscription.provider_subscription_ref, subscription.provider_subscription_token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack could not resume this subscription") from exc
    subscription.status = "active"
    subscription.cancel_at_period_end = False
    subscription.cancelled_at = None
    await db.commit()
    return {"status": subscription.status, "cancel_at_period_end": False}


@router.get("/billing/entitlements")
async def entitlements(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.scalars(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.status == "active"))
    return [{"code": item.code, "source": item.source, "expires_at": item.expires_at} for item in result.all()]


@router.post("/billing/paystack/webhook", status_code=202)
async def paystack_webhook(request: Request, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    body = await request.body()
    if not verify_paystack_signature(body, request.headers.get("x-paystack-signature")):
        raise HTTPException(status_code=401, detail="Invalid payment signature")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Payment webhook body is not valid JSON") from exc
    event_name = payload.get("event", "unknown")
    data = payload.get("data", {}) or {}
    event_id = request.headers.get("x-paystack-event-id") or f"{event_name}:{data.get('id') or data.get('reference') or payload.get('id')}"
    if not event_id:
        raise HTTPException(status_code=400, detail="Payment event has no stable identifier")
    existing = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == str(event_id)))
    if existing:
        if not existing.processed and get_settings().billing_webhook_processing_enabled:
            background_tasks.add_task(process_payment_event_by_id, existing.id)
        return {"status": "accepted"}
    event = PaymentEvent(provider_event_id=str(event_id), event_type=event_name, payload=payload, processed=False)
    db.add(event)
    await db.commit()
    if get_settings().billing_webhook_processing_enabled:
        background_tasks.add_task(process_payment_event_by_id, event.id)
    return {"status": "accepted"}
