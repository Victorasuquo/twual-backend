"""Viewer and live analytics for opportunities and reels (workstream D).

Privacy rule (matches the privacy policy): admins see every viewer with email. A Source
(organisation member, analyst role or above) sees only Runner viewers, by name, never email;
staff and other organisations' accounts are left out of the list (but counted in the totals).
Anonymous reel viewers appear as `anon: true` with no identity.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Opportunity, OpportunityEvent, OpportunityView, Reel, User, WatchSession
from .reels import EXTERNAL_OPEN_DEVICE, WATCHING_NOW_SECONDS, aware, utcnow

VIEW_EVENT_SOURCES = {"impression": "line", "qualified_view": "line", "click": "detail", "detail_view": "detail"}
VIEW_SOURCES = ("line", "detail", "share", "reel")
VIEWING_NOW_MINUTES = 5


def _ts(value: datetime | None) -> float:
    value = aware(value)
    return value.timestamp() if value else 0.0


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    a, b = aware(a), aware(b)
    if a is None or b is None:
        return a or b
    return max(a, b)


def _earlier(a: datetime | None, b: datetime | None) -> datetime | None:
    a, b = aware(a), aware(b)
    if a is None or b is None:
        return a or b
    return min(a, b)


async def opportunity_viewers(db: AsyncSession, opportunity_id: str, *, admin: bool, limit: int, offset: int) -> dict:
    per_user: dict[str, dict] = {}
    total_views = 0
    rows = await db.execute(
        select(OpportunityView.user_id, OpportunityView.source, func.count(OpportunityView.id), func.min(OpportunityView.created_at), func.max(OpportunityView.created_at))
        .where(OpportunityView.opportunity_id == opportunity_id)
        .group_by(OpportunityView.user_id, OpportunityView.source)
    )
    for user_id, source, count, first, last in rows.all():
        _merge(per_user, user_id, source if source in VIEW_SOURCES else "line", int(count), first, last)
        total_views += int(count)
    events = await db.execute(
        select(OpportunityEvent.user_id, OpportunityEvent.event_type, func.count(OpportunityEvent.id), func.min(OpportunityEvent.created_at), func.max(OpportunityEvent.created_at))
        .where(OpportunityEvent.opportunity_id == opportunity_id, OpportunityEvent.user_id.is_not(None), OpportunityEvent.event_type.in_(list(VIEW_EVENT_SOURCES)))
        .group_by(OpportunityEvent.user_id, OpportunityEvent.event_type)
    )
    for user_id, event_type, count, first, last in events.all():
        _merge(per_user, user_id, VIEW_EVENT_SOURCES[event_type], int(count), first, last)
        total_views += int(count)
    users = {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(list(per_user))))).all()} if per_user else {}
    listed = [(user_id, data) for user_id, data in per_user.items() if user_id in users and (admin or users[user_id].role == "runner")]
    listed.sort(key=lambda item: _ts(item[1]["last_seen"]), reverse=True)
    viewers = []
    for user_id, data in listed[offset:offset + limit]:
        user = users[user_id]
        viewers.append({
            "user_id": user_id,
            "full_name": user.full_name,
            "email": user.email if admin else None,
            "first_seen": data["first_seen"],
            "last_seen": data["last_seen"],
            "views": data["views"],
            "sources": [source for source in VIEW_SOURCES if source in data["sources"]],
        })
    return {"total_views": total_views, "unique_viewers": len(per_user), "listed_viewers": len(listed), "viewers": viewers}


def _merge(per_user: dict[str, dict], user_id: str, source: str, count: int, first: datetime | None, last: datetime | None) -> None:
    entry = per_user.setdefault(user_id, {"views": 0, "sources": set(), "first_seen": None, "last_seen": None})
    entry["views"] += count
    entry["sources"].add(source)
    entry["first_seen"] = _earlier(entry["first_seen"], first)
    entry["last_seen"] = _later(entry["last_seen"], last)


def _session_rows_query(reel_ids: list[str]):
    return select(WatchSession).where(WatchSession.reel_id.in_(reel_ids))


def _aggregate(sessions: list[WatchSession]) -> dict:
    cutoff = utcnow() - timedelta(seconds=WATCHING_NOW_SECONDS)
    watched = [item for item in sessions if item.device != EXTERNAL_OPEN_DEVICE]
    external = len(sessions) - len(watched)
    views = len(sessions)
    total = round(sum(item.seconds_watched or 0 for item in watched), 1)
    completed = sum(1 for item in watched if item.completed)
    viewers = {item.user_id or f"anon:{item.anon_id}" for item in sessions}
    return {
        "views": views,
        "unique_viewers": len(viewers),
        "total_watch_seconds": total,
        "avg_watch_seconds": round(total / len(watched), 1) if watched else 0.0,
        "completion_rate": round(completed / len(watched), 4) if watched else 0.0,
        "watchers_now": sum(1 for item in watched if item.ended_at is None and (aware(item.last_heartbeat_at) or cutoff) >= cutoff),
        "external_opens": external,
    }


async def reel_viewers(db: AsyncSession, reel_id: str, *, admin: bool, limit: int, offset: int) -> dict:
    sessions = list((await db.scalars(_session_rows_query([reel_id]))).all())
    result = _aggregate(sessions)
    per_viewer: dict[str, dict] = {}
    for item in sessions:
        key = item.user_id or f"anon:{item.anon_id}"
        entry = per_viewer.setdefault(key, {"user_id": item.user_id, "seconds_watched": 0.0, "max_position": 0.0, "completed": False, "last_seen": None})
        entry["seconds_watched"] += item.seconds_watched or 0
        entry["max_position"] = max(entry["max_position"], item.max_position or 0)
        entry["completed"] = entry["completed"] or bool(item.completed)
        entry["last_seen"] = _later(entry["last_seen"], item.ended_at or item.last_heartbeat_at)
    user_ids = [entry["user_id"] for entry in per_viewer.values() if entry["user_id"]]
    users = {user.id: user for user in (await db.scalars(select(User).where(User.id.in_(user_ids)))).all()} if user_ids else {}
    listed = []
    for entry in per_viewer.values():
        user = users.get(entry["user_id"] or "")
        if entry["user_id"] and (not user or (not admin and user.role != "runner")):
            continue
        listed.append({
            "user_id": entry["user_id"],
            "full_name": user.full_name if user else None,
            "anon": entry["user_id"] is None,
            "seconds_watched": round(entry["seconds_watched"], 1),
            "max_position": round(entry["max_position"], 1),
            "completed": entry["completed"],
            "last_seen": entry["last_seen"],
        })
    listed.sort(key=lambda item: _ts(item["last_seen"]), reverse=True)
    result["viewers"] = listed[offset:offset + limit]
    return result


async def organisation_reel_analytics(db: AsyncSession, organisation_id: str) -> dict:
    reels = list((await db.scalars(select(Reel).where(Reel.organisation_id == organisation_id).order_by(Reel.created_at.desc()))).all())
    sessions = list((await db.scalars(_session_rows_query([reel.id for reel in reels]))).all()) if reels else []
    by_reel: dict[str, list[WatchSession]] = {}
    for item in sessions:
        by_reel.setdefault(item.reel_id, []).append(item)
    rows = [{"reel_id": reel.id, "title": reel.title, "status": reel.status, "provider": reel.provider, **_aggregate(by_reel.get(reel.id, []))} for reel in reels]
    return {
        "organisation_id": organisation_id,
        "totals": {
            "reels": len(reels),
            "views": sum(row["views"] for row in rows),
            "total_watch_seconds": round(sum(row["total_watch_seconds"] for row in rows), 1),
            "watchers_now": sum(row["watchers_now"] for row in rows),
        },
        "reels": rows,
    }


async def live_activity(db: AsyncSession, limit: int = 200) -> dict:
    now = utcnow()
    cutoff = now - timedelta(seconds=WATCHING_NOW_SECONDS)
    watching = await db.execute(
        select(WatchSession, Reel.title, User.full_name)
        .join(Reel, Reel.id == WatchSession.reel_id)
        .outerjoin(User, User.id == WatchSession.user_id)
        .where(WatchSession.ended_at.is_(None), WatchSession.last_heartbeat_at >= cutoff)
        .order_by(WatchSession.last_heartbeat_at.desc())
        .limit(limit)
    )
    watching_now = [
        {"user_id": item.user_id, "full_name": full_name, "reel": {"id": item.reel_id, "title": title}, "position": round(item.max_position or 0, 1), "last_heartbeat_at": aware(item.last_heartbeat_at)}
        for item, title, full_name in watching.all()
    ]
    since = now - timedelta(minutes=VIEWING_NOW_MINUTES)
    latest: dict[tuple[str, str], dict] = {}
    views = await db.execute(
        select(OpportunityView.user_id, OpportunityView.opportunity_id, OpportunityView.source, OpportunityView.created_at)
        .where(OpportunityView.created_at >= since).limit(limit * 5)
    )
    events = await db.execute(
        select(OpportunityEvent.user_id, OpportunityEvent.opportunity_id, OpportunityEvent.event_type, OpportunityEvent.created_at)
        .where(OpportunityEvent.created_at >= since, OpportunityEvent.user_id.is_not(None)).limit(limit * 5)
    )
    for user_id, opportunity_id, source, at in [*views.all(), *events.all()]:
        source = VIEW_EVENT_SOURCES.get(source, source)
        key = (user_id, opportunity_id)
        at = aware(at)
        if key not in latest or (at and latest[key]["at"] and at > latest[key]["at"]):
            latest[key] = {"user_id": user_id, "opportunity_id": opportunity_id, "source": source, "at": at}
    entries = sorted(latest.values(), key=lambda item: item["at"] or now, reverse=True)[:limit]
    user_ids = {item["user_id"] for item in entries}
    opp_ids = {item["opportunity_id"] for item in entries}
    users = {user.id: user.full_name for user in (await db.scalars(select(User).where(User.id.in_(user_ids)))).all()} if user_ids else {}
    opps = {opp.id: opp.title for opp in (await db.scalars(select(Opportunity).where(Opportunity.id.in_(opp_ids)))).all()} if opp_ids else {}
    viewing_now = [
        {"user_id": item["user_id"], "full_name": users.get(item["user_id"]), "opportunity": {"id": item["opportunity_id"], "title": opps.get(item["opportunity_id"], "")}, "source": item["source"], "at": item["at"]}
        for item in entries if item["opportunity_id"] in opps
    ]
    return {"watching_now": watching_now, "viewing_now": viewing_now}
