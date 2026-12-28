from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Opportunity, RunnerProfile


def calculate_fit(profile: RunnerProfile | None, opportunity: Opportunity) -> int:
    if not profile:
        return 0
    interests = {item.lower() for item in (profile.interests or [])}
    skills = {item.lower() for item in (profile.skills or [])}
    haystack = f"{opportunity.title} {opportunity.summary} {opportunity.category}".lower()
    interest_hits = sum(1 for value in interests if value in haystack)
    skill_hits = sum(1 for value in skills if value in haystack)
    score = min(80, interest_hits * 12 + skill_hits * 8)
    if profile.location and profile.location.lower() in opportunity.location.lower():
        score += 15
    deadline = opportunity.deadline
    if deadline and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    if deadline and deadline < datetime.now(timezone.utc):
        return 0
    return min(99, score + 20)


async def ranked_opportunities(db: AsyncSession, profile: RunnerProfile | None) -> list[tuple[Opportunity, int]]:
    result = await db.scalars(
        select(Opportunity).where(Opportunity.status == "published").order_by(Opportunity.created_at.desc())
    )
    ranked = [(item, calculate_fit(profile, item)) for item in result.all()]
    return sorted(ranked, key=lambda row: (row[1], row[0].created_at), reverse=True)
