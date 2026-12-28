"""Free-tier daily opportunity quota. Owned by workstream C.

Contract (keep stable; routers/line.py, share and reels code call these):

    await quota_status(db, user) -> QuotaStatus
    await admit(db, user, opportunity_ids, source) -> set[str]
        Records views for today's Africa/Lagos date and returns the subset of ids the user
        may see in full. Already-viewed-today ids are always admitted. Pro is unlimited.
        Commits the session (view rows must be durable even if the caller only reads).
    is_pro(db, user) -> bool  (async)

Free users: settings.free_daily_opportunity_limit (5) distinct opportunities per Lagos day,
every category including scholarships. Reels do not count.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .billing import active_pro_entitlement
from .config import get_settings
from .models import Opportunity, OpportunityView, User

LAGOS = ZoneInfo("Africa/Lagos")
VIEW_SOURCES = {"line", "detail", "share", "reel", "collection"}


@dataclass
class QuotaStatus:
    plan: str  # free|pro
    limit: int | None  # None = unlimited
    used: int
    remaining: int | None
    resets_at: str  # ISO timestamp of next Lagos midnight

    def as_dict(self) -> dict:
        return asdict(self)


def lagos_today(now: datetime | None = None) -> date:
    return (now or datetime.now(LAGOS)).astimezone(LAGOS).date()


def next_reset(now: datetime | None = None) -> datetime:
    today = lagos_today(now)
    return datetime.combine(today + timedelta(days=1), time.min, tzinfo=LAGOS)


async def is_pro(db: AsyncSession, user: User) -> bool:
    """Active twual_pro (or legacy twual_plus) entitlement whose expires_at is null or future."""
    return await active_pro_entitlement(db, user.id) is not None


async def _viewed_today(db: AsyncSession, user_id: str, today: date) -> set[str]:
    rows = await db.scalars(select(OpportunityView.opportunity_id).where(OpportunityView.user_id == user_id, OpportunityView.view_date == today))
    return set(rows.all())


async def quota_status(db: AsyncSession, user: User) -> QuotaStatus:
    today = lagos_today()
    used = int(await db.scalar(select(func.count(func.distinct(OpportunityView.opportunity_id))).where(OpportunityView.user_id == user.id, OpportunityView.view_date == today)) or 0)
    resets_at = next_reset().isoformat()
    if await is_pro(db, user):
        return QuotaStatus(plan="pro", limit=None, used=used, remaining=None, resets_at=resets_at)
    limit = max(0, int(get_settings().free_daily_opportunity_limit))
    return QuotaStatus(plan="free", limit=limit, used=used, remaining=max(0, limit - used), resets_at=resets_at)


async def admit(db: AsyncSession, user: User, opportunity_ids: list[str], source: str) -> set[str]:
    ordered = list(dict.fromkeys(str(item) for item in opportunity_ids if item))
    if not ordered:
        return set()
    source = source if source in VIEW_SOURCES else "line"
    # Serialise concurrent admits for one user on Postgres so two requests cannot both take
    # the last free slot. SQLite ignores FOR UPDATE (it serialises writers anyway).
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    existing = set((await db.scalars(select(Opportunity.id).where(Opportunity.id.in_(ordered)))).all())
    ordered = [item for item in ordered if item in existing]
    today = lagos_today()
    viewed = await _viewed_today(db, user.id, today)
    admitted = {item for item in ordered if item in viewed}
    new_ids = [item for item in ordered if item not in viewed]
    if not await is_pro(db, user):
        remaining = max(0, int(get_settings().free_daily_opportunity_limit) - len(viewed))
        new_ids = new_ids[:remaining]
    for opportunity_id in new_ids:
        try:
            async with db.begin_nested():
                db.add(OpportunityView(user_id=user.id, opportunity_id=opportunity_id, view_date=today, source=source))
                await db.flush()
        except IntegrityError:
            pass  # a concurrent request recorded the same view; it is still admitted
        admitted.add(opportunity_id)
    await db.commit()
    return admitted
