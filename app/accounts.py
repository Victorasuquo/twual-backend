"""Account lifecycle shared by self-service and admin actions: erase (delete) a Runner."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    ActionToken,
    EmailPreference,
    Entitlement,
    Lock,
    Move,
    MoveStep,
    Notification,
    OAuthState,
    OpportunityFeedback,
    OpportunityView,
    OrganisationMembership,
    Resume,
    RunnerProfile,
    ShareLink,
    TrustReport,
    User,
    WatchSession,
)


async def erase_user(db: AsyncSession, user: User) -> None:
    """Redact personal data while keeping minimum financial and audit records. Caller commits."""
    await db.execute(delete(MoveStep).where(MoveStep.user_id == user.id))
    for model in (ActionToken, Resume, RunnerProfile, Lock, Move, OpportunityFeedback, OpportunityView, EmailPreference, Entitlement, Notification, OAuthState):
        await db.execute(delete(model).where(model.user_id == user.id))
    await db.execute(delete(TrustReport).where(TrustReport.user_id == user.id))
    await db.execute(delete(OrganisationMembership).where(OrganisationMembership.user_id == user.id))
    await db.execute(update(WatchSession).where(WatchSession.user_id == user.id).values(user_id=None))
    await db.execute(update(ShareLink).where(ShareLink.sharer_user_id == user.id).values(sharer_user_id=None))
    user.email = f"deleted-{user.id}@redacted.twual"
    user.full_name = "Deleted Runner"
    user.password_hash = None
    user.google_sub = None
    user.avatar_url = None
    user.avatar_key = None
    user.bio = None
    user.email_verified = False
    user.token_version = (user.token_version or 0) + 1
    user.deleted_at = datetime.now(timezone.utc)


def avatar_for(user: User) -> str | None:
    """The uploaded photo if there is one, else the Google picture."""
    from .storage import public_url

    return public_url(user.avatar_key) if user.avatar_key else user.avatar_url


def stage_label(slug: str | None) -> str | None:
    from . import taxonomy

    return next((item["label"] for item in taxonomy.CAREER_STAGES if item["slug"] == slug), slug)


def education_label(slug: str | None) -> str | None:
    from . import taxonomy

    return next((item["label"] for item in taxonomy.EDUCATION_LEVELS if item["slug"] == slug), slug) if slug else None
