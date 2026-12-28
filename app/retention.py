from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete

from .config import get_settings
from .db import SessionLocal
from .models import ActionToken, EmailDelivery


async def enforce_postgres_retention() -> dict[str, int]:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    async with SessionLocal() as db:
        token_result = await db.execute(delete(ActionToken).where(ActionToken.expires_at < now - timedelta(days=settings.retention_action_token_days)))
        email_result = await db.execute(delete(EmailDelivery).where(EmailDelivery.created_at < now - timedelta(days=settings.retention_email_delivery_days)))
        await db.commit()
    return {"action_tokens": token_result.rowcount or 0, "email_deliveries": email_result.rowcount or 0}
