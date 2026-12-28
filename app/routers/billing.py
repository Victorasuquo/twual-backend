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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..billing import (
    FREE_CODE,
    PRO_CODE,
    PRO_CODES,
    PlanDefinition,
    active_pro_entitlement,
    apply_provider_event,
    entitlement_is_current,
    free_plan,
    latest_pro_subscription,
    pro_plan,
    process_payment_event_by_id,
    verification_event,
    webhook_event_id,
)
from ..config import get_settings
from ..db import get_db
from ..dependencies import current_user
from ..models import (
    BillingCheckoutSession,
    BillingPayment,
    Entitlement,
    PaymentEvent,
    Subscription,
    User,
)
from ..providers import PaystackProvider, verify_paystack_signature
from ..quota import quota_status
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


def plan_response(plan: PlanDefinition, configured: bool | None = None) -> BillingPlanResponse:
    settings = get_settings()
    if configured is None:
        configured = plan.code == FREE_CODE or bool(settings.paystack_secret_key and plan.paystack_plan_code)
    return BillingPlanResponse(code=plan.code, display_name=plan.display_name, price_minor=plan.price_minor, currency=plan.currency, interval=plan.interval, features=plan.features, active=plan.active, paystack_configured=configured)


@router.get("/billing/plans", response_model=list[BillingPlanResponse])
async def billing_plans(db: AsyncSession = Depends(get_db)) -> list[BillingPlanResponse]:
    pro = await pro_plan(db)
    plans = [plan_response(free_plan())]
    if pro.active:
        plans.append(plan_response(pro))
    return plans


@router.get("/me/quota")
async def my_quota(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    """{plan: free|pro, limit: int|null, used, remaining: int|null, resets_at} for today (Africa/Lagos)."""
    return (await quota_status(db, user)).as_dict()


@router.post("/billing/checkout", response_model=BillingCheckoutResponse)
async def billing_checkout(payload: BillingCheckoutRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutResponse:
    settings = get_settings()
    plan = await pro_plan(db)
    if not plan.active:
        raise HTTPException(status_code=404, detail="Twual Pro is not available right now")
    if await active_pro_entitlement(db, user.id):
        raise HTTPException(status_code=409, detail="Twual Pro is already active for this account")
    pending = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user.id, BillingCheckoutSession.plan_code.in_(PRO_CODES), BillingCheckoutSession.status == "pending").order_by(BillingCheckoutSession.created_at.desc()))
    if pending and pending.authorization_url and pending.amount >= plan.price_minor and (not pending.expires_at or not is_expired(pending.expires_at)):
        return BillingCheckoutResponse(reference=pending.reference, authorization_url=pending.authorization_url, checkout_session_id=pending.id, status=pending.status)

    reference = f"twual_{secrets.token_urlsafe(18)}"
    session = BillingCheckoutSession(user_id=user.id, plan_code=PRO_CODE, reference=reference, amount=plan.price_minor, currency=plan.currency, status="pending", expires_at=datetime.now(timezone.utc) + timedelta(hours=2))
    db.add(session)
    await db.flush()
    try:
        checkout = await PaystackProvider().initialize_transaction(email=user.email, amount=session.amount, currency=session.currency, plan_code=plan.paystack_plan_code, metadata={"user_id": user.id, "product": PRO_CODE, "checkout_session_id": session.id}, callback_url=settings.paystack_callback_url or f"{settings.frontend_url.rstrip('/')}/app/billing/result", reference=reference)
    except Exception as exc:
        session.status = "failed"
        session.provider_response = {"error": str(exc)[:500]}
        await db.commit()
        raise HTTPException(status_code=503, detail="Paystack checkout is temporarily unavailable") from exc
    session.authorization_url = checkout.get("authorization_url")
    session.provider_response = checkout
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code.in_(PRO_CODES), Subscription.status == "pending"))
    if not subscription:
        db.add(Subscription(user_id=user.id, plan_code=PRO_CODE, status="pending"))
    await db.commit()
    if not session.authorization_url:
        raise HTTPException(status_code=503, detail="Paystack did not return a checkout URL")
    return BillingCheckoutResponse(reference=reference, authorization_url=session.authorization_url, checkout_session_id=session.id, status=session.status)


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
    return BillingSummaryResponse(current_plan=plan_response(pro) if entitlement else plan_response(free_plan()), subscription=SubscriptionResponse.model_validate(subscription) if subscription else None, entitlement_active=bool(entitlement), pending_checkout=pending_active, latest_payment_status=payment.status if payment else None, next_billing_date=subscription.current_period_end if subscription and entitlement else None)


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
    message = "Payment is being confirmed by Paystack." if status == "pending" else ("The amount paid did not match the Twual Pro price. Contact support for help." if status == "rejected" else None)
    return BillingCheckoutStatusResponse(reference=reference, status=status, plan_code=PRO_CODE if session.plan_code in PRO_CODES else session.plan_code, authorization_url=session.authorization_url, payment_status=payment.status if payment else None, subscription_status=subscription.status if subscription else None, entitlement_active=bool(entitlement), message=message)


@router.post("/billing/checkout/{reference}/verify", response_model=BillingCheckoutStatusResponse)
async def verify_billing_checkout(reference: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutStatusResponse:
    session = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference, BillingCheckoutSession.user_id == user.id))
    if not session:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    try:
        result = await PaystackProvider().verify_transaction(reference)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack verification is temporarily unavailable") from exc
    if str(result.get("reference") or reference) != reference:
        raise HTTPException(status_code=502, detail="Paystack returned a different transaction")
    event_name, provider_status = verification_event(result)
    if event_name:
        event_id = f"verification:{reference}:{result.get('id') or 'unknown'}:{provider_status}"
        event = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == event_id))
        if not event:
            event = PaymentEvent(provider_event_id=event_id, event_type=event_name, payload={"event": event_name, "data": result}, processed=True)
            try:
                async with db.begin_nested():
                    db.add(event)
                    await db.flush()
                await apply_provider_event(db, event_name, event.payload)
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
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code.in_(PRO_CODES), Subscription.status == "non_renewing").order_by(Subscription.created_at.desc()))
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
    return [{"code": PRO_CODE if item.code in PRO_CODES else item.code, "source": item.source, "expires_at": item.expires_at} for item in result.all() if entitlement_is_current(item)]


@router.post("/billing/paystack/webhook", status_code=202)
async def paystack_webhook(request: Request, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    body = await request.body()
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
    event = PaymentEvent(provider_event_id=event_id, event_type=event_name, payload=payload, processed=False)
    db.add(event)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()  # concurrent duplicate delivery
        return {"status": "accepted"}
    if get_settings().billing_webhook_processing_enabled:
        background_tasks.add_task(process_payment_event_by_id, event.id)
    return {"status": "accepted"}
