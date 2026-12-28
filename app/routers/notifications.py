"""In-app notifications, email preferences and signed one-click unsubscribe. Owned by workstream B."""

from datetime import datetime, timezone
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..dependencies import current_user
from ..email_templates import CATEGORY_LABELS, NON_TRANSACTIONAL_CATEGORIES
from ..models import Notification, User
from ..notify import (
    apply_unsubscribe,
    get_preferences,
    preferences_payload,
    preferences_url,
    verify_unsubscribe_token,
)
from ..schemas import EmailPreferenceUpdate, NotificationResponse

router = APIRouter()


@router.get("/notifications", response_model=list[NotificationResponse])
async def list_notifications(
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    before: datetime | None = Query(default=None, description="Return notifications created before this time (cursor)"),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> list[NotificationResponse]:
    query = select(Notification).where(Notification.user_id == user.id)
    if unread_only:
        query = query.where(Notification.read_at.is_(None))
    if before is not None:
        query = query.where(Notification.created_at < (before if before.tzinfo else before.replace(tzinfo=timezone.utc)))
    result = await db.scalars(query.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit))
    return [NotificationResponse.model_validate(item) for item in result.all()]


@router.get("/notifications/unread-count")
async def unread_count(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, int]:
    count = await db.scalar(select(func.count(Notification.id)).where(Notification.user_id == user.id, Notification.read_at.is_(None)))
    return {"count": int(count or 0)}


@router.post("/notifications/read-all")
async def mark_all_read(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, int]:
    result = await db.execute(
        update(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None)).values(read_at=datetime.now(timezone.utc)).execution_options(synchronize_session=False)
    )
    await db.commit()
    return {"updated": int(result.rowcount or 0)}


@router.post("/notifications/{notification_id}/read", response_model=NotificationResponse)
async def mark_notification_read(notification_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> NotificationResponse:
    item = await db.scalar(select(Notification).where(Notification.id == notification_id, Notification.user_id == user.id))
    if not item:
        raise HTTPException(status_code=404, detail="Notification not found")
    if item.read_at is None:
        item.read_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(item)
    return NotificationResponse.model_validate(item)


@router.get("/me/email-preferences")
async def email_preferences(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    preferences = await get_preferences(db, user.id)
    await db.commit()
    return preferences_payload(preferences)


@router.patch("/me/email-preferences")
async def update_email_preferences(payload: EmailPreferenceUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    preferences = await get_preferences(db, user.id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        # Account and security email can't be switched off; it's always delivered.
        if field in NON_TRANSACTIONAL_CATEGORIES and value is not None:
            setattr(preferences, field, value)
    await db.commit()
    return {"status": "updated", **preferences_payload(preferences)}


@router.patch("/me/preferences")
async def update_preferences(payload: EmailPreferenceUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await update_email_preferences(payload, user, db)


def _page(title: str, message: str, *, form_token: str | None = None, status_code: int = 200) -> HTMLResponse:
    form = ""
    if form_token:
        form = (
            f'<form method="post" action="?token={escape(form_token)}"><input type="hidden" name="List-Unsubscribe" value="One-Click">'
            '<button type="submit">Unsubscribe</button></form>'
        )
    body = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex"><title>{escape(title)} | Twual</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#f3efe5;color:#17221c;font-family:"Avenir Next","Helvetica Neue",Arial,sans-serif;padding:20px;box-sizing:border-box}}main{{max-width:440px;background:#fffaf0;border:1px solid #d9d5cb;border-radius:16px;padding:32px}}.mark{{display:inline-grid;place-items:center;width:26px;height:26px;border-radius:50% 50% 50% 3px;background:#184d38;color:#f3efe5;font-weight:800}}h1{{font-size:26px;letter-spacing:-.04em;margin:18px 0 12px}}p{{color:#667067;line-height:1.6}}a{{color:#184d38;font-weight:700}}button{{border:0;border-radius:999px;padding:13px 22px;background:#e7b92d;color:#17221c;font:inherit;font-weight:700;cursor:pointer}}button:focus-visible,a:focus-visible{{outline:3px solid #184d38;outline-offset:3px}}</style></head>
<body><main><span class="mark" aria-hidden="true">t</span> <strong>twual</strong><h1>{escape(title)}</h1><p>{escape(message)}</p>{form}<p><a href="{escape(preferences_url())}">Manage all email preferences</a></p></main></body></html>"""
    return HTMLResponse(body, status_code=status_code, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"})


def _label(category: str) -> str:
    return "all Twual reminders and digests" if category == "all" else CATEGORY_LABELS.get(category, category)


@router.get("/notifications/unsubscribe", response_class=HTMLResponse, include_in_schema=False)
async def unsubscribe_confirm(token: str = "", db: AsyncSession = Depends(get_db)) -> HTMLResponse:
    """Show a confirm button. Link scanners prefetch GET links, so only POST changes anything."""
    verified = verify_unsubscribe_token(token)
    if not verified:
        return _page("This link isn't valid", "The unsubscribe link is broken or has been changed. You can manage your emails from your Twual settings.", status_code=400)
    _, category = verified
    return _page("Unsubscribe from Twual emails?", f"You'll stop getting {_label(category)}. Account and security emails still arrive.", form_token=token)


@router.post("/notifications/unsubscribe", response_class=HTMLResponse, include_in_schema=False)
async def unsubscribe(token: str = "", db: AsyncSession = Depends(get_db)) -> HTMLResponse:
    """RFC 8058 one-click unsubscribe target (mail clients POST here) and the confirm form."""
    verified = verify_unsubscribe_token(token)
    if not verified:
        return _page("This link isn't valid", "The unsubscribe link is broken or has been changed. You can manage your emails from your Twual settings.", status_code=400)
    user_id, category = verified
    if not await apply_unsubscribe(db, user_id, category):
        return _page("Account not found", "This account no longer exists, so it won't get any more email from us.", status_code=404)
    return _page("You're unsubscribed", f"You won't get {_label(category)} any more. You can turn them back on any time.")
