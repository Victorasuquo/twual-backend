"""Admin → Customers: Runner metrics, a searchable paginated list, one customer's activity, and
account actions (suspend, reactivate, sign out everywhere, delete). Every action is audited."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, time, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import Select, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import taxonomy
from ..accounts import avatar_for, education_label, erase_user, stage_label
from ..billing import PRO_CODES, active_pro_entitlement, latest_pro_subscription
from ..db import get_db
from ..dependencies import admin_user
from ..models import (
    AuditLog,
    Entitlement,
    Lock,
    Move,
    Opportunity,
    OpportunityView,
    Organisation,
    RunnerProfile,
    User,
    WatchSession,
)
from ..quota import LAGOS, lagos_today
from ..text_safety import like_pattern

router = APIRouter()

Status = Literal["active", "suspended", "deleted", "all"]
Plan = Literal["pro", "free", "all"]
Joined = Literal["today", "7d", "30d", "all"]
Sort = Literal["newest", "oldest", "name", "active"]


class SuspendRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class DeleteRequest(BaseModel):
    confirm_email: str = Field(min_length=3, max_length=320)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _lagos_day_start(days_ago: int = 0) -> datetime:
    day = lagos_today() - timedelta(days=days_ago)
    return datetime.combine(day, time.min, tzinfo=LAGOS).astimezone(timezone.utc)


def _pro_exists():
    now = _now()
    return exists().where(
        Entitlement.user_id == User.id, Entitlement.code.in_(PRO_CODES), Entitlement.status == "active",
        or_(Entitlement.expires_at.is_(None), Entitlement.expires_at > now),
    )


def _customers(role: str) -> Select:
    query = select(User)
    return query.where(User.role == "runner") if role == "runner" else query.where(User.role != "admin")


def country_of(location: str | None) -> str | None:
    """'Lagos, Nigeria' -> 'Nigeria'; an old bare Nigerian state ('Lagos') -> 'Nigeria'."""
    if not location:
        return None
    if "," in location:
        return location.rsplit(",", 1)[1].strip() or None
    if location in taxonomy.NIGERIAN_STATES:
        return "Nigeria"
    if location.lower() in taxonomy.COUNTRY_BY_NAME:
        return taxonomy.COUNTRY_BY_NAME[location.lower()]["name"]
    return None


def region_of(location: str | None) -> str | None:
    if not location:
        return None
    if "," in location:
        return location
    return f"{location}, Nigeria" if location in taxonomy.NIGERIAN_STATES else None


def interest_category(slug: str) -> str:
    """An interest is a category slug or a tag slug; tags roll up to their interest field."""
    label = taxonomy.category_label(slug)
    if label:
        return label
    tag = taxonomy.interest_tags().get(slug)
    if tag:
        return next((field["label"] for field in taxonomy.INTEREST_FIELDS if field["slug"] == tag["field"]), tag["label"])
    return slug.replace("-", " ").title()


def status_of(user: User) -> str:
    return "deleted" if user.deleted_at else "suspended" if user.suspended_at else "active"


def _top(counter: Counter, limit: int = 8) -> list[dict]:
    return [{"label": label, "count": count} for label, count in counter.most_common(limit)]


@router.get("/admin/customers/metrics")
async def customer_metrics(role: Literal["runner", "all"] = "runner", _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    base = _customers(role).where(User.deleted_at.is_(None)).subquery()
    total = await db.scalar(select(func.count()).select_from(base)) or 0

    async def joined_since(start: datetime, end: datetime | None = None) -> int:
        conditions = [base.c.created_at >= start] + ([base.c.created_at < end] if end else [])
        return await db.scalar(select(func.count()).select_from(base).where(*conditions)) or 0

    today_start = _lagos_day_start(0)
    new_today = await joined_since(today_start)
    new_yesterday = await joined_since(_lagos_day_start(1), today_start)
    new_7d = await joined_since(_lagos_day_start(6))
    prev_7d = await joined_since(_lagos_day_start(13), _lagos_day_start(6))
    active_today = await db.scalar(
        select(func.count(func.distinct(OpportunityView.user_id))).join(base, base.c.id == OpportunityView.user_id).where(OpportunityView.view_date == lagos_today())
    ) or 0
    now = _now()
    pro = await db.scalar(
        select(func.count(func.distinct(Entitlement.user_id))).join(base, base.c.id == Entitlement.user_id).where(
            Entitlement.code.in_(PRO_CODES), Entitlement.status == "active", or_(Entitlement.expires_at.is_(None), Entitlement.expires_at > now),
        )
    ) or 0
    verified = await db.scalar(select(func.count()).select_from(base).where(base.c.email_verified.is_(True))) or 0
    suspended = await db.scalar(select(func.count()).select_from(base).where(base.c.suspended_at.is_not(None))) or 0

    profiles = (await db.execute(select(RunnerProfile.location, RunnerProfile.interests).join(base, base.c.id == RunnerProfile.user_id))).all()
    onboarded = sum(1 for _, interests in profiles if interests)
    regions: Counter = Counter()
    countries: Counter = Counter()
    categories: Counter = Counter()
    for location, interests in profiles:
        if region := region_of(location):
            regions[region] += 1
        if country := country_of(location):
            countries[country] += 1
        for category in {interest_category(slug) for slug in (interests or [])}:
            categories[category] += 1
    locked = Counter(dict((await db.execute(
        select(Opportunity.category, func.count()).join(Lock, Lock.opportunity_id == Opportunity.id).join(base, base.c.id == Lock.user_id).group_by(Opportunity.category)
    )).all()))

    signups = []
    for days_ago in range(13, -1, -1):
        start = _lagos_day_start(days_ago)
        end = _lagos_day_start(days_ago - 1) if days_ago else None
        signups.append({"date": (lagos_today() - timedelta(days=days_ago)).isoformat(), "count": await joined_since(start, end)})

    def pct(part: int) -> int:
        return round(part * 100 / total) if total else 0

    return {
        "total": total, "new_today": new_today, "new_yesterday": new_yesterday, "active_today": active_today,
        "new_7d": new_7d, "new_prev_7d": prev_7d, "pro": pro, "pro_percent": pct(pro),
        "verified_percent": pct(verified), "onboarded_percent": pct(onboarded), "suspended": suspended,
        "signups_14d": signups, "top_regions": _top(regions), "top_countries": _top(countries),
        "top_categories": _top(categories), "locked_categories": _top(Counter({taxonomy.category_label(k) or k: v for k, v in locked.items()})),
    }


@router.get("/admin/customers")
async def list_customers(
    q: str | None = Query(default=None, max_length=120),
    status: Status = "active",
    plan: Plan = "all",
    joined: Joined = "all",
    country: str | None = Query(default=None, max_length=120),
    role: Literal["runner", "all"] = "runner",
    sort: Sort = "newest",
    page: int = Query(default=1, ge=1, le=10_000),
    page_size: int = Query(default=20, ge=5, le=100),
    _: User = Depends(admin_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    query = _customers(role).outerjoin(RunnerProfile, RunnerProfile.user_id == User.id)
    if status == "active":
        query = query.where(User.deleted_at.is_(None), User.suspended_at.is_(None))
    elif status == "suspended":
        query = query.where(User.deleted_at.is_(None), User.suspended_at.is_not(None))
    elif status == "deleted":
        query = query.where(User.deleted_at.is_not(None))
    if q:
        term = like_pattern(q.lower())  # the admin's % and _ match literally
        query = query.where(or_(func.lower(User.email).like(term, escape="\\"), func.lower(User.full_name).like(term, escape="\\"), func.lower(RunnerProfile.location).like(term, escape="\\")))
    if plan == "pro":
        query = query.where(_pro_exists())
    elif plan == "free":
        query = query.where(~_pro_exists())
    if joined != "all":
        query = query.where(User.created_at >= _lagos_day_start({"today": 0, "7d": 6, "30d": 29}[joined]))
    if country:
        name = country.strip()
        query = query.where(or_(func.lower(RunnerProfile.location).like("%, " + name.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"), escape="\\"), func.lower(RunnerProfile.location) == name.lower(),
                                *([RunnerProfile.location.in_(taxonomy.NIGERIAN_STATES)] if name.lower() == "nigeria" else [])))

    total = await db.scalar(select(func.count()).select_from(query.with_only_columns(User.id).subquery())) or 0
    last_active = select(func.max(OpportunityView.created_at)).where(OpportunityView.user_id == User.id).scalar_subquery()
    order = {
        "newest": (User.created_at.desc(), User.id), "oldest": (User.created_at.asc(), User.id),
        "name": (func.lower(User.full_name).asc(), User.id), "active": (last_active.desc().nulls_last(), User.id),
    }[sort]
    rows = (await db.execute(
        query.add_columns(RunnerProfile.location, last_active.label("last_active"), _pro_exists().label("is_pro"),
                          select(func.count()).where(Lock.user_id == User.id).scalar_subquery().label("locks"))
        .order_by(*order).offset((page - 1) * page_size).limit(page_size)
    )).all()
    items = [{
        "id": user.id, "full_name": user.full_name, "email": user.email, "avatar_url": avatar_for(user), "role": user.role,
        "status": status_of(user), "plan": "pro" if is_pro else "free", "email_verified": bool(user.email_verified),
        "location": location, "country": country_of(location), "joined_at": user.created_at, "last_active_at": active,
        "locks": int(locks or 0),
    } for user, location, active, is_pro, locks in rows]
    return {"items": items, "page": page, "page_size": page_size, "total": total, "pages": max(1, -(-total // page_size))}


async def _customer_or_404(db: AsyncSession, user_id: str) -> User:
    user = await db.get(User, user_id)
    if not user or user.role == "admin":
        raise HTTPException(status_code=404, detail="Customer not found")
    return user


def _opportunity_brief(opportunity: Opportunity, org: Organisation | None) -> dict:
    return {
        "id": opportunity.id, "title": opportunity.title, "category": taxonomy.category_label(opportunity.category) or opportunity.category,
        "deadline": opportunity.deadline, "status": opportunity.status, "organisation": org.name if org else getattr(opportunity, "source_name", None),
    }


@router.get("/admin/customers/{user_id}")
async def customer_detail(user_id: str, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    user = await _customer_or_404(db, user_id)
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    locks = (await db.execute(
        select(Lock.created_at, Opportunity, Organisation).join(Opportunity, Opportunity.id == Lock.opportunity_id)
        .outerjoin(Organisation, Organisation.id == Opportunity.organisation_id).where(Lock.user_id == user.id).order_by(Lock.created_at.desc()).limit(200)
    )).all()
    moves = (await db.execute(
        select(Move, Opportunity, Organisation).join(Opportunity, Opportunity.id == Move.opportunity_id)
        .outerjoin(Organisation, Organisation.id == Opportunity.organisation_id).where(Move.user_id == user.id).order_by(Move.updated_at.desc()).limit(200)
    )).all()
    views = (await db.execute(
        select(OpportunityView.created_at, OpportunityView.source, Opportunity.id, Opportunity.title).join(Opportunity, Opportunity.id == OpportunityView.opportunity_id)
        .where(OpportunityView.user_id == user.id).order_by(OpportunityView.created_at.desc()).limit(20)
    )).all()
    seen_total = await db.scalar(select(func.count(func.distinct(OpportunityView.opportunity_id))).where(OpportunityView.user_id == user.id)) or 0
    seen_today = await db.scalar(select(func.count()).select_from(OpportunityView).where(OpportunityView.user_id == user.id, OpportunityView.view_date == lagos_today())) or 0
    reels, seconds = (await db.execute(select(func.count(func.distinct(WatchSession.reel_id)), func.coalesce(func.sum(WatchSession.seconds_watched), 0)).where(WatchSession.user_id == user.id))).one()
    pro = await active_pro_entitlement(db, user.id)
    subscription = await latest_pro_subscription(db, user.id)
    history = (await db.scalars(select(AuditLog).where(AuditLog.entity_type == "user", AuditLog.entity_id == user.id).order_by(AuditLog.created_at.desc()).limit(20))).all()
    constraints = (profile.constraints if profile else None) or {}
    return {
        "id": user.id, "full_name": user.full_name, "email": user.email, "avatar_url": avatar_for(user), "bio": user.bio, "role": user.role,
        "status": status_of(user), "suspended_at": user.suspended_at, "suspended_reason": user.suspended_reason, "deleted_at": user.deleted_at,
        "email_verified": bool(user.email_verified), "sign_in": [method for method, on in (("password", bool(user.password_hash)), ("google", bool(user.google_sub))) if on],
        "joined_at": user.created_at,
        "profile": {
            "nationality": profile.nationality if profile else None, "location": profile.location if profile else None,
            "career_stage": stage_label(profile.career_stage) if profile else None, "education_level": education_label(constraints.get("education_level")),
            "interests": [taxonomy.interest_label(slug) for slug in (profile.interests or [])] if profile else [],
            "skills": list(profile.skills or []) if profile else [], "completion_percent": (profile.completion_percent or 0) if profile else 0,
        },
        "plan": {
            "name": "pro" if pro else "free", "pro_until": pro.expires_at if pro else None,
            "subscription": {"status": subscription.status, "interval": subscription.billing_interval or "month", "currency": subscription.currency or "NGN",
                             "current_period_end": subscription.current_period_end, "cancel_at_period_end": subscription.cancel_at_period_end} if subscription else None,
        },
        "stats": {
            "locked": len(locks), "moves": len(moves), "opportunities_seen": int(seen_total), "seen_today": int(seen_today),
            "reels_watched": int(reels or 0), "watch_minutes": round(float(seconds or 0) / 60),
        },
        "locks": [{**_opportunity_brief(opportunity, org), "locked_at": locked_at} for locked_at, opportunity, org in locks],
        "moves": [{**_opportunity_brief(opportunity, org), "move_status": move.status, "updated_at": move.updated_at} for move, opportunity, org in moves],
        "recent_views": [{"id": opportunity_id, "title": title, "source": source, "viewed_at": at} for at, source, opportunity_id, title in views],
        "history": [{"action": item.action, "at": item.created_at, "actor_id": item.actor_id, "details": item.metadata_json or {}} for item in history],
    }


def _audit(db: AsyncSession, actor: User, action: str, user: User, details: dict | None = None) -> None:
    db.add(AuditLog(actor_id=actor.id, action=action, entity_type="user", entity_id=user.id, metadata_json=details or {}))


def _not_deleted(user: User) -> None:
    if user.deleted_at:
        raise HTTPException(status_code=409, detail="This account has been deleted")


@router.post("/admin/customers/{user_id}/suspend")
async def suspend_customer(user_id: str, payload: SuspendRequest, admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    user = await _customer_or_404(db, user_id)
    _not_deleted(user)
    user.suspended_at = _now()
    user.suspended_reason = payload.reason.strip()
    user.token_version = int(user.token_version or 0) + 1  # sign them out everywhere
    _audit(db, admin, "user.suspended", user, {"reason": user.suspended_reason})
    await db.commit()
    return {"id": user.id, "status": status_of(user), "suspended_at": user.suspended_at, "suspended_reason": user.suspended_reason}


@router.post("/admin/customers/{user_id}/reactivate")
async def reactivate_customer(user_id: str, admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    user = await _customer_or_404(db, user_id)
    _not_deleted(user)
    user.suspended_at = None
    user.suspended_reason = None
    _audit(db, admin, "user.reactivated", user)
    await db.commit()
    return {"id": user.id, "status": status_of(user)}


@router.post("/admin/customers/{user_id}/sign-out")
async def sign_out_customer(user_id: str, admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    user = await _customer_or_404(db, user_id)
    _not_deleted(user)
    user.token_version = int(user.token_version or 0) + 1
    _audit(db, admin, "user.signed_out", user)
    await db.commit()
    return {"id": user.id, "status": status_of(user)}


@router.post("/admin/customers/{user_id}/delete")
async def delete_customer(user_id: str, payload: DeleteRequest, admin: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Erase the account the same way self-service deletion does. The admin retypes the email."""
    user = await _customer_or_404(db, user_id)
    _not_deleted(user)
    if payload.confirm_email.strip().lower() != user.email.lower():
        raise HTTPException(status_code=422, detail="Type the customer's email address exactly to confirm")
    _audit(db, admin, "user.deleted", user, {"by": "admin"})
    await erase_user(db, user)
    await db.commit()
    return {"id": user.id, "status": "deleted"}

