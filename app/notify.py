"""Notifications: in-app rows plus Resend email. Owned by workstream B.

Contract used by other modules (keep these signatures stable):

    await send_template(db, to, template, context, *, user=None, category="transactional")
        Send one email from a named template. `to` is an email address. Records an
        EmailDelivery row. Transactional templates ignore preferences; other categories
        honour EmailPreference. Never raises on provider failure (records the error).

    await notify(db, user, notification_type, title, body, *, data=None, dedupe_key,
                 email_template=None, email_context=None, category="transactional")
        Create an in-app Notification (idempotent on dedupe_key) and optionally email it.

Templates: verify_email, password_reset, welcome, source_invite, org_verified,
org_rejected, opportunity_approved, opportunity_rejected, deadline_reminder,
application_reminder, weekly_digest, quota_reset.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import EmailDelivery, Notification, User
from .providers import send_resend_email


async def send_template(
    db: AsyncSession,
    to: str,
    template: str,
    context: dict[str, Any],
    *,
    user: User | None = None,
    category: str = "transactional",
) -> EmailDelivery:
    """Phase-0 stub: plain HTML. Workstream B replaces this with branded templates + retries."""
    subject = str(context.get("subject") or template.replace("_", " ").title())
    link = context.get("link")
    html = f"<p>{context.get('body', subject)}</p>" + (f'<p><a href="{link}">{link}</a></p>' if link else "")
    delivery = EmailDelivery(user_id=user.id if user else None, recipient=to, template=template, status="queued")
    db.add(delivery)
    try:
        message_id, status = await send_resend_email(to, subject, html)
        delivery.provider_message_id, delivery.status = message_id, status
    except Exception as exc:  # noqa: BLE001 - email failure must never break the request
        delivery.status, delivery.error = "failed", str(exc)[:1000]
    await db.flush()
    return delivery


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
    existing = await db.scalar(select(Notification).where(Notification.dedupe_key == dedupe_key))
    if existing:
        return None
    notification = Notification(
        user_id=user.id, notification_type=notification_type, title=title, body=body,
        data=data or {}, dedupe_key=dedupe_key,
    )
    db.add(notification)
    await db.flush()
    if email_template:
        await send_template(db, user.email, email_template, {"subject": title, "body": body, **(email_context or {})}, user=user, category=category)
    return notification
