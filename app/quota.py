"""Free-tier daily opportunity quota. Owned by workstream C.

Contract (keep stable; routers/line.py, share and reels code call these):

    await quota_status(db, user) -> QuotaStatus
    await admit(db, user, opportunity_ids, source) -> set[str]
        Records views for today's Africa/Lagos date and returns the subset of ids the user
        may see in full. Already-viewed-today ids are always admitted. Pro is unlimited.
    is_pro(db, user) -> bool  (async)

Free users: settings.free_daily_opportunity_limit (5) distinct opportunities per Lagos day,
every category including scholarships. Reels do not count.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from .models import User

LAGOS = ZoneInfo("Africa/Lagos")


@dataclass
class QuotaStatus:
    plan: str  # free|pro
    limit: int | None  # None = unlimited
    used: int
    remaining: int | None
    resets_at: str  # ISO timestamp of next Lagos midnight

    def as_dict(self) -> dict:
        return asdict(self)


def next_reset() -> datetime:
    now = datetime.now(LAGOS)
    return datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=LAGOS)


async def is_pro(db: AsyncSession, user: User) -> bool:
    return False  # Phase-0 stub; workstream C implements entitlement lookup.


async def quota_status(db: AsyncSession, user: User) -> QuotaStatus:
    return QuotaStatus(plan="free", limit=None, used=0, remaining=None, resets_at=next_reset().isoformat())


async def admit(db: AsyncSession, user: User, opportunity_ids: list[str], source: str) -> set[str]:
    return set(opportunity_ids)  # Phase-0 stub: admits everything until workstream C lands.
