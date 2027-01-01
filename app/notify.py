"""Notifications: in-app rows plus branded Resend email. Owned by workstream B.

Contract used by other modules (keep these signatures stable):

    await send_template(db, to, template, context, *, user=None, category="transactional")
        Send one email from a named template. `to` is an email address. Records an
        EmailDelivery row (flushed, not committed: the caller commits). Transactional
        templates ignore preferences; other categories honour EmailPreference. Never raises.

    await notify(db, user, notification_type, title, body, *, data=None, dedupe_key,
                 email_template=None, email_context=None, category="transactional")
        Create an in-app Notification (idempotent on dedupe_key) and optionally email it.
        Returns the new Notification, or None when the dedupe_key was already used.

Templates: see app.email_templates.TEMPLATES.

Delivery: the first attempt is sent inline. A retryable failure (Resend 429/5xx or a network
error) is handed to the `app.worker.deliver_email` Celery task, which retries with exponential
backoff up to 5 times, when the broker is reachable. Otherwise the row is marked failed.
Resend's Idempotency-Key is the EmailDelivery id, so retries never double-send.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .email_templates import (
    NON_TRANSACTIONAL_CATEGORIES,
    TRANSACTIONAL,
    UnknownTemplate,
    render,
    template_category,
)
from .models import EmailDelivery, EmailPreference, Notification, User, new_id
from .providers import ResendError, send_resend_email

logger = logging.getLogger(__name__)

UNSUBSCRIBE_CATEGORIES = (*NON_TRANSACTIONAL_CATEGORIES, "all")
MAX_DELIVERY_RETRIES = 5


# ---------------------------------------------------------------------------------------------
# Signed one-click unsubscribe
# ---------------------------------------------------------------------------------------------

def _unsubscribe_key() -> bytes:
    settings = get_settings()
    if settings.unsubscribe_secret:
        return settings.unsubscribe_secret.encode()
    # Derived, not reused: a leaked unsubscribe key must not be usable to forge JWTs.
    return hmac.new(settings.jwt_secret.encode(), b"twual-unsubscribe-v1", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def unsubscribe_token(user_id: str, category: str) -> str:
    if category not in UNSUBSCRIBE_CATEGORIES:
        raise ValueError(f"Cannot unsubscribe from category {category!r}")
    message = f"{user_id}:{category}".encode()
    signature = hmac.new(_unsubscribe_key(), message, hashlib.sha256).digest()
    return f"{_b64(message)}.{_b64(signature)}"


def verify_unsubscribe_token(token: str | None) -> tuple[str, str] | None:
    """Return (user_id, category) for a valid token, else None. Constant-time comparison."""
    if not token or token.count(".") != 1 or len(token) > 512:
        return None
    payload, signature = token.split(".")
    try:
        message, given = _unb64(payload), _unb64(signature)
        user_id, category = message.decode().rsplit(":", 1)
    except (ValueError, UnicodeDecodeError):
        return None
    expected = hmac.new(_unsubscribe_key(), message, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, given) or category not in UNSUBSCRIBE_CATEGORIES or not user_id:
        return None
    return user_id, category


def unsubscribe_url(user_id: str, category: str) -> str:
    settings = get_settings()
    base = settings.public_api_url.rstrip("/") + settings.api_prefix
    return f"{base}/notifications/unsubscribe?token={unsubscribe_token(user_id, category)}"


def preferences_url() -> str:
    return get_settings().frontend_url.rstrip("/") + "/settings/notifications"


async def apply_unsubscribe(db: AsyncSession, user_id: str, category: str) -> bool:
    """Turn the category (or every non-transactional category) off. False if the user is gone."""
    user = await db.scalar(select(User).where(User.id == user_id))
    if not user:
        return False
    preferences = await get_preferences(db, user_id)
    for field in (NON_TRANSACTIONAL_CATEGORIES if category == "all" else (category,)):
        setattr(preferences, field, False)
    await db.commit()
    return True


# ---------------------------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------------------------

async def get_preferences(db: AsyncSession, user_id: str) -> EmailPreference:
    """Return the user's EmailPreference, creating the all-on default row if missing."""
    preferences = await db.scalar(select(EmailPreference).where(EmailPreference.user_id == user_id))
    if not preferences:
        preferences = EmailPreference(user_id=user_id, transactional=True, opportunity_digest=True, deadline_reminders=True, source_updates=True)
        db.add(preferences)
        await db.flush()
    return preferences


def preferences_payload(preferences: EmailPreference) -> dict[str, bool]:
    return {
        "transactional": True if preferences.transactional is None else bool(preferences.transactional),
        **{field: bool(getattr(preferences, field) if getattr(preferences, field) is not None else True) for field in NON_TRANSACTIONAL_CATEGORIES},
    }


async def category_enabled(db: AsyncSession, user_id: str | None, category: str) -> bool:
    if category == TRANSACTIONAL or category not in NON_TRANSACTIONAL_CATEGORIES or not user_id:
        return True
    preferences = await db.scalar(select(EmailPreference).where(EmailPreference.user_id == user_id))
    value = getattr(preferences, category, True) if preferences else True
    return True if value is None else bool(value)


def effective_category(template: str, category: str) -> str:
    """A reminder or digest stays opt-out-able even if a caller forgets to pass its category."""
    if category in NON_TRANSACTIONAL_CATEGORIES:
        return category
    return template_category(template)


# ---------------------------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------------------------

async def broker_available() -> bool:
    """True when the Celery broker (Redis) answers a ping within a second."""
    try:
        from redis.asyncio import from_url

        client = from_url(get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1)
        try:
            return bool(await client.ping())
        finally:
            await client.aclose()
    except Exception:  # noqa: BLE001 - an unreachable broker just means "send inline only".
        return False


def enqueue_retry(delivery_id: str, payload: dict[str, Any], countdown: int = 60) -> bool:
    try:
        from .worker import deliver_email

        deliver_email.apply_async(args=[delivery_id, payload], countdown=countdown, retry=False)
        return True
    except Exception as exc:  # noqa: BLE001 - enqueue failure is recorded on the delivery row.
        logger.warning("Could not enqueue email retry for %s: %s", delivery_id, exc)
        return False


async def deliver_payload(payload: dict[str, Any]) -> tuple[str | None, str]:
    """Send a prepared message. Raises ResendError."""
    return await send_resend_email(
        payload["to"], payload["subject"], payload["html"], text=payload.get("text"), from_email=payload.get("from_email"),
        reply_to=payload.get("reply_to"), headers=payload.get("headers") or None, tags=payload.get("tags") or None,
        idempotency_key=payload.get("idempotency_key"),
    )


async def send_template(
    db: AsyncSession,
    to: str,
    template: str,
    context: dict[str, Any],
    *,
    user: User | None = None,
    category: str = "transactional",
) -> EmailDelivery:
    settings = get_settings()
    user_id = user.id if user else None
    category = effective_category(template, category)
    delivery = EmailDelivery(id=new_id(), user_id=user_id, recipient=to, template=template, status="queued")
    db.add(delivery)
    try:
        if user is not None and user.deleted_at is not None:
            delivery.status = "suppressed_deleted"
            return delivery
        if not await category_enabled(db, user_id, category):
            delivery.status = "suppressed_preference"
            return delivery
        transactional = category == TRANSACTIONAL
        unsubscribe = unsubscribe_url(user_id, category) if (not transactional and user_id) else None
        rendered = render(template, context or {}, unsubscribe_url=unsubscribe, manage_url=None if transactional else preferences_url())
        headers: dict[str, str] = {}
        if unsubscribe:
            headers["List-Unsubscribe"] = f"<{unsubscribe}>"
            headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        payload = {
            "to": to, "subject": rendered.subject, "html": rendered.html, "text": rendered.text,
            "from_email": settings.resend_from_email if transactional else settings.resend_notifications_from_email,
            "reply_to": settings.resend_reply_to, "headers": headers, "tags": {"template": template, "category": category},
            "idempotency_key": f"email-{delivery.id}",
        }
        try:
            message_id, status = await deliver_payload(payload)
            delivery.provider_message_id, delivery.status = message_id, status
        except ResendError as exc:
            delivery.error = str(exc)[:1000]
            if exc.retryable and await broker_available() and enqueue_retry(delivery.id, payload):
                delivery.status = "retrying"
            else:
                delivery.status = "failed"
    except UnknownTemplate:
        delivery.status, delivery.error = "failed", f"Unknown email template {template!r}"
    except Exception as exc:
        logger.exception("Email %s to user %s failed", template, user_id)
        delivery.status, delivery.error = "failed", str(exc)[:1000]
    finally:
        try:
            await db.flush()
        except Exception:
            logger.exception("Could not record EmailDelivery for %s", template)
    return delivery


async def send_welcome_once(db: AsyncSession, user: User) -> EmailDelivery | None:
    """Send the welcome email the first time an account has a verified address (Google sign-up, or
    confirming the email after a password sign-up). Never twice: an earlier attempt that did not
    fail counts as sent."""
    already = await db.scalar(
        select(EmailDelivery.id).where(EmailDelivery.user_id == user.id, EmailDelivery.template == "welcome", EmailDelivery.status != "failed").limit(1)
    )
    if already:
        return None
    link = get_settings().frontend_url.rstrip("/") + "/app"
    return await send_template(db, user.email, "welcome", {"name": user.full_name, "link": link}, user=user)


async def notify(
    db: AsyncSession,
    user: User,
    notification_type: str,
    title: str,
    body: str,
    *,
    dedupe_key: str,
    data: dict[str, Any] | None = None,
    email_template: str | None = None,
    email_context: dict[str, Any] | None = None,
    category: str = "transactional",
) -> Notification | None:
    values = {
        "id": new_id(), "user_id": user.id, "notification_type": notification_type[:60], "title": title[:180], "body": body,
        "data": data or {}, "dedupe_key": dedupe_key[:180],
    }
    # INSERT .. ON CONFLICT DO NOTHING keeps this idempotent even under concurrent workers.
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        statement = pg_insert(Notification).values(**values).on_conflict_do_nothing(index_elements=["dedupe_key"])
    elif dialect == "sqlite":
        statement = sqlite_insert(Notification).values(**values).on_conflict_do_nothing(index_elements=["dedupe_key"])
    else:  # pragma: no cover - only Postgres and SQLite are supported
        if await db.scalar(select(Notification.id).where(Notification.dedupe_key == values["dedupe_key"])):
            return None
        db.add(Notification(**values))
        await db.flush()
        statement = None
    if statement is not None:
        result = await db.execute(statement)
        if not result.rowcount:
            return None
    notification = await db.scalar(select(Notification).where(Notification.id == values["id"]))
    if email_template:
        context = {"name": user.full_name, **(email_context or {})}
        await send_template(db, user.email, email_template, context, user=user, category=category)
    return notification
