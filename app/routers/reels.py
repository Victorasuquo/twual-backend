"""Reels: intake and moderation, the public feed, watch tracking and viewer analytics (workstream D).

Instagram "open" taps are recorded as a WatchSession with 0 seconds, `ended_at` set at once and
`device = "external:instagram"`: they count as a view (and mark the reel seen for ranking) but
are excluded from watch time, completion and "watching now".
"""
from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..analytics import (
    live_activity,
    opportunity_viewers,
    organisation_reel_analytics,
    reel_viewers,
)
from ..db import get_db
from ..dependencies import admin_user, current_user
from ..models import (
    AuditLog,
    Opportunity,
    Organisation,
    Reel,
    RunnerProfile,
    ShareLink,
    User,
    WatchSession,
)
from ..reels import (
    ANON_ID,
    EXTERNAL_OPEN_DEVICE,
    anon_from_request,
    aware,
    build_reel_payloads,
    clean_tags,
    enrich,
    opportunity_organisation_id,
    optional_user,
    parse_video_url,
    reel_payload,
    user_from_token,
    utcnow,
    visible_reels_query,
)
from ..schemas import (
    AdminReelSubmit,
    ManagedReelResponse,
    ReelFeedResponse,
    ReelRejectRequest,
    ReelResponse,
    ReelSubmit,
    ReelUpdate,
    WatchEndRequest,
    WatchHeartbeatRequest,
    WatchStartRequest,
)
from .common import organisation_member

router = APIRouter()

EDITOR_ROLES = {"owner", "admin", "editor"}
ANALYST_ROLES = {"owner", "admin", "editor", "analyst"}
FEED_WINDOW = 1000
HEARTBEAT_MIN_INTERVAL_SECONDS = 2.0
HEARTBEAT_MAX_CREDIT_SECONDS = 10.0
POSITION_SLACK_SECONDS = 2.0


# --- Intake and moderation ---------------------------------------------------------------------

async def _review_notes(db: AsyncSession, reels: list[Reel]) -> dict[str, dict]:
    rejected = [reel.id for reel in reels if reel.status == "rejected"]
    notes: dict[str, dict] = {}
    if rejected:
        logs = await db.scalars(select(AuditLog).where(AuditLog.entity_type == "reel", AuditLog.action == "reel.rejected", AuditLog.entity_id.in_(rejected)).order_by(AuditLog.created_at))
        for log in logs.all():
            notes[log.entity_id] = {"review_note": (log.metadata_json or {}).get("reason")}
    return {reel.id: {"status": reel.status, "published_at": aware(reel.published_at), "created_at": aware(reel.created_at), "review_note": None, **notes.get(reel.id, {})} for reel in reels}


async def managed_payloads(db: AsyncSession, reels: list[Reel]) -> list[ManagedReelResponse]:
    return await build_reel_payloads(db, reels, ManagedReelResponse, await _review_notes(db, reels))  # type: ignore[return-value]


async def _check_opportunity(db: AsyncSession, opportunity_id: str | None, organisation_id: str | None, is_admin: bool) -> None:
    if not opportunity_id:
        return
    item = await db.get(Opportunity, opportunity_id)
    if not item:
        raise HTTPException(status_code=422, detail="Linked opportunity not found")
    if not is_admin and await opportunity_organisation_id(db, item) != organisation_id:
        raise HTTPException(status_code=422, detail="You can only link your organisation's opportunities")


def _audit(db: AsyncSession, user: User, action: str, reel: Reel, **metadata) -> None:
    db.add(AuditLog(actor_id=user.id, action=action, entity_type="reel", entity_id=reel.id, metadata_json=metadata))


async def _create_reel(db: AsyncSession, user: User, org: Organisation | None, payload: ReelSubmit, is_admin: bool) -> ManagedReelResponse:
    try:
        video = parse_video_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if org and org.status == "suspended":
        raise HTTPException(status_code=403, detail="This organisation is suspended")
    await _check_opportunity(db, payload.opportunity_id, org.id if org else None, is_admin)
    duplicate = await db.scalar(select(Reel.id).where(
        Reel.provider == video.provider, Reel.provider_video_id == video.video_id, Reel.status != "rejected",
        Reel.organisation_id.is_(None) if org is None else Reel.organisation_id == org.id,
    ))
    if duplicate:
        raise HTTPException(status_code=409, detail="This video has already been added")
    meta = await enrich(video, title=payload.title, orientation=payload.orientation)
    auto_publish = is_admin or bool(org and org.verified)
    reel = Reel(
        organisation_id=org.id if org else None,
        opportunity_id=payload.opportunity_id,
        provider=video.provider,
        provider_video_id=video.video_id,
        source_url=video.canonical_url,
        thumbnail_url=meta.thumbnail_url,
        orientation=meta.orientation,
        title=meta.title or "",
        caption=payload.caption,
        tags=clean_tags(payload.tags),
        status="published" if auto_publish else "pending",
        published_at=utcnow() if auto_publish else None,
        created_by=user.id,
    )
    db.add(reel)
    await db.flush()
    _audit(db, user, "reel.submitted", reel, status=reel.status, organisation_id=reel.organisation_id)
    await db.commit()
    await db.refresh(reel)
    return (await managed_payloads(db, [reel]))[0]


@router.post("/sources/{source_id}/reels", status_code=201, response_model=ManagedReelResponse)
async def submit_source_reel(source_id: str, payload: ReelSubmit, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> ManagedReelResponse:
    is_admin = user.role == "admin"
    if not is_admin:
        await organisation_member(source_id, user.id, db, EDITOR_ROLES)
    org = await db.get(Organisation, source_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found")
    return await _create_reel(db, user, org, payload, is_admin)


@router.post("/admin/reels", status_code=201, response_model=ManagedReelResponse)
async def submit_admin_reel(payload: AdminReelSubmit, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> ManagedReelResponse:
    org = None
    if payload.organisation_id:
        org = await db.get(Organisation, payload.organisation_id)
        if not org:
            raise HTTPException(status_code=404, detail="Organisation not found")
    return await _create_reel(db, user, org, payload, True)


@router.get("/sources/{source_id}/reels", response_model=list[ManagedReelResponse])
async def list_source_reels(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[ManagedReelResponse]:
    if user.role != "admin":
        await organisation_member(source_id, user.id, db)
    reels = list((await db.scalars(select(Reel).where(Reel.organisation_id == source_id).order_by(Reel.created_at.desc()))).all())
    return await managed_payloads(db, reels)


@router.get("/sources/{source_id}/reels/analytics")
async def source_reel_analytics(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    if user.role != "admin":
        await organisation_member(source_id, user.id, db, ANALYST_ROLES)
    return await organisation_reel_analytics(db, source_id)


async def _apply_update(db: AsyncSession, user: User, reel: Reel, payload: ReelUpdate, is_admin: bool) -> ManagedReelResponse:
    changes = payload.model_dump(exclude_unset=True)
    if "opportunity_id" in changes:
        await _check_opportunity(db, changes["opportunity_id"], reel.organisation_id, is_admin)
        reel.opportunity_id = changes["opportunity_id"]
    for field in ("title", "caption", "orientation"):
        if field in changes and (changes[field] is not None or field == "caption"):
            setattr(reel, field, changes[field])
    if changes.get("tags") is not None:
        reel.tags = clean_tags(changes["tags"])
    org = await db.get(Organisation, reel.organisation_id) if reel.organisation_id else None
    trusted = is_admin or bool(org and org.verified)
    if changes and not is_admin:
        if trusted and reel.status == "rejected":
            reel.status, reel.published_at = "published", utcnow()
        elif not trusted:
            # Trustcore: an unverified organisation's edits go back through review.
            reel.status, reel.published_at = "pending", None
    _audit(db, user, "reel.updated", reel, fields=sorted(changes), status=reel.status)
    await db.commit()
    await db.refresh(reel)
    return (await managed_payloads(db, [reel]))[0]


async def _delete_reel(db: AsyncSession, user: User, reel: Reel) -> Response:
    await db.execute(delete(WatchSession).where(WatchSession.reel_id == reel.id))
    await db.execute(delete(ShareLink).where(ShareLink.target_type == "reel", ShareLink.target_id == reel.id))
    _audit(db, user, "reel.deleted", reel, title=reel.title, organisation_id=reel.organisation_id)
    await db.delete(reel)
    await db.commit()
    return Response(status_code=204)


async def _source_reel(db: AsyncSession, source_id: str, reel_id: str, user: User) -> Reel:
    if user.role != "admin":
        await organisation_member(source_id, user.id, db, EDITOR_ROLES)
    reel = await db.get(Reel, reel_id)
    if not reel or reel.organisation_id != source_id:
        raise HTTPException(status_code=404, detail="Reel not found")
    return reel


@router.patch("/sources/{source_id}/reels/{reel_id}", response_model=ManagedReelResponse)
async def update_source_reel(source_id: str, reel_id: str, payload: ReelUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> ManagedReelResponse:
    reel = await _source_reel(db, source_id, reel_id, user)
    return await _apply_update(db, user, reel, payload, user.role == "admin")


@router.delete("/sources/{source_id}/reels/{reel_id}", status_code=204)
async def delete_source_reel(source_id: str, reel_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> Response:
    return await _delete_reel(db, user, await _source_reel(db, source_id, reel_id, user))


@router.get("/admin/reels", response_model=list[ManagedReelResponse])
async def admin_list_reels(status: str | None = Query(default=None, pattern="^(pending|published|rejected)$"), limit: int = Query(default=100, ge=1, le=500), _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[ManagedReelResponse]:
    query = select(Reel).order_by(Reel.created_at.desc()).limit(limit)
    if status:
        query = query.where(Reel.status == status)
    return await managed_payloads(db, list((await db.scalars(query)).all()))


async def _admin_reel(db: AsyncSession, reel_id: str) -> Reel:
    reel = await db.get(Reel, reel_id)
    if not reel:
        raise HTTPException(status_code=404, detail="Reel not found")
    return reel


@router.patch("/admin/reels/{reel_id}", response_model=ManagedReelResponse)
async def admin_update_reel(reel_id: str, payload: ReelUpdate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> ManagedReelResponse:
    return await _apply_update(db, user, await _admin_reel(db, reel_id), payload, True)


@router.delete("/admin/reels/{reel_id}", status_code=204)
async def admin_delete_reel(reel_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> Response:
    return await _delete_reel(db, user, await _admin_reel(db, reel_id))


@router.post("/admin/reels/{reel_id}/approve", response_model=ManagedReelResponse)
async def approve_reel(reel_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> ManagedReelResponse:
    reel = await _admin_reel(db, reel_id)
    if reel.status != "published":
        reel.status, reel.published_at = "published", utcnow()
    _audit(db, user, "reel.approved", reel)
    await db.commit()
    await db.refresh(reel)
    return (await managed_payloads(db, [reel]))[0]


@router.post("/admin/reels/{reel_id}/reject", response_model=ManagedReelResponse)
async def reject_reel(reel_id: str, payload: ReelRejectRequest, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> ManagedReelResponse:
    reel = await _admin_reel(db, reel_id)
    reel.status, reel.published_at = "rejected", None
    _audit(db, user, "reel.rejected", reel, reason=payload.reason)
    await db.commit()
    await db.refresh(reel)
    return (await managed_payloads(db, [reel]))[0]


@router.get("/admin/live")
async def admin_live(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await live_activity(db)


# --- Feed --------------------------------------------------------------------------------------

def _encode_cursor(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> dict:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(data, dict) or not isinstance(data.get("i"), str) or not isinstance(data.get("p"), (int, float)):
            raise TypeError
        return data
    except (TypeError, ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


def _ts(value: datetime | None) -> float:
    value = aware(value)
    return round(value.timestamp(), 6) if value else 0.0


def _interest_match(reel_tags: list, title: str, interests: list[str]) -> bool:
    """Profile interests are taxonomy slugs (e.g. "software-engineering"); reel tags are free text
    from organisations (e.g. "Tech"). Compare normalised slugs and the human labels."""
    if not interests:
        return False
    from ..taxonomy import interest_label, normalise_interest, slugify

    wanted = {slugify(value) for value in interests} | {slugify(interest_label(value)) for value in interests}
    tag_slugs = {slugify(str(tag)) for tag in reel_tags or []} | {
        slug for slug in (normalise_interest(str(tag)) for tag in reel_tags or []) if slug
    }
    if wanted & tag_slugs or any(w and t and (w in t or t in w) for w in wanted for t in tag_slugs):
        return True
    lowered = title.lower()
    return any(interest_label(value).lower() in lowered for value in interests)


@router.get("/reels", response_model=ReelFeedResponse)
async def reel_feed(cursor: str | None = Query(default=None, max_length=400), limit: int = Query(default=10, ge=1, le=30), user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> ReelFeedResponse:
    state = _decode_cursor(cursor) if cursor else None
    if user is None:
        query = visible_reels_query().order_by(Reel.published_at.desc(), Reel.id.desc()).limit(limit + 1)
        if state:
            try:
                after = datetime.fromisoformat(str(state.get("d")))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid cursor") from exc
            after = after if after.tzinfo else after.replace(tzinfo=timezone.utc)
            query = query.where(or_(Reel.published_at < after, and_(Reel.published_at == after, Reel.id < state["i"])))
        reels = list((await db.scalars(query)).all())
        page, more = reels[:limit], len(reels) > limit
        next_cursor = _encode_cursor({"p": _ts(page[-1].published_at), "d": aware(page[-1].published_at).isoformat(), "i": page[-1].id}) if more and page else None
        return ReelFeedResponse(items=await build_reel_payloads(db, page), next_cursor=next_cursor)
    # Signed in: unwatched first, then interest match, then recency. The "watched" set is frozen
    # at the first page's time (cursor field t) so pages stay stable while the Runner watches.
    snapshot = float(state["t"]) if state and isinstance(state.get("t"), (int, float)) else utcnow().timestamp()
    rows = (await db.execute(
        visible_reels_query().with_only_columns(Reel.id, Reel.published_at, Reel.tags, Reel.title).order_by(Reel.published_at.desc()).limit(FEED_WINDOW)
    )).all()
    watched = set((await db.scalars(select(WatchSession.reel_id).where(WatchSession.user_id == user.id, WatchSession.started_at < datetime.fromtimestamp(snapshot, tz=timezone.utc)).distinct())).all())
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    interests = [str(value).strip().lower() for value in (profile.interests if profile else []) or [] if str(value).strip()]
    keyed = sorted(((1 if reel_id in watched else 0, 0 if _interest_match(tags, title, interests) else 1, -_ts(published_at), reel_id) for reel_id, published_at, tags, title in rows))
    if state:
        last = (int(state.get("w", 0)), int(state.get("m", 0)), -float(state["p"]), state["i"])
        keyed = [key for key in keyed if key > last]
    page_keys, more = keyed[:limit], len(keyed) > limit
    reels_by_id = {reel.id: reel for reel in (await db.scalars(select(Reel).where(Reel.id.in_([key[3] for key in page_keys])))).all()} if page_keys else {}
    page = [reels_by_id[key[3]] for key in page_keys if key[3] in reels_by_id]
    next_cursor = None
    if more and page_keys:
        w, m, p, i = page_keys[-1]
        next_cursor = _encode_cursor({"w": w, "m": m, "p": -p, "i": i, "t": snapshot})
    return ReelFeedResponse(items=await build_reel_payloads(db, page), next_cursor=next_cursor)


async def _visible_reel(db: AsyncSession, reel_id: str) -> Reel:
    reel = await db.scalar(visible_reels_query().where(Reel.id == reel_id))
    if not reel:
        raise HTTPException(status_code=404, detail="Reel not found")
    return reel


@router.get("/reels/{reel_id}", response_model=ReelResponse)
async def get_reel(reel_id: str, db: AsyncSession = Depends(get_db)) -> ReelResponse:
    return await reel_payload(db, await _visible_reel(db, reel_id))


# --- Watch tracking ----------------------------------------------------------------------------

def _owns(session: WatchSession, user: User | None, anon: str | None) -> bool:
    if user and session.user_id == user.id:
        return True
    return bool(anon and session.anon_id and session.anon_id == anon)


@router.post("/reels/{reel_id}/watch", status_code=201)
async def start_watch(reel_id: str, payload: WatchStartRequest, request: Request, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    reel = await _visible_reel(db, reel_id)
    anon = anon_from_request(request)
    if not user and not anon:
        raise HTTPException(status_code=400, detail="Sign in or send an X-Twual-Anon header")
    now = utcnow()
    session = WatchSession(reel_id=reel.id, user_id=user.id if user else None, anon_id=anon, started_at=now, last_heartbeat_at=now, orientation=payload.orientation, device=payload.device)
    db.add(session)
    await db.commit()
    return {"session_id": session.id}


async def _owned_session(db: AsyncSession, session_id: str, user: User | None, anon: str | None) -> WatchSession:
    session = await db.get(WatchSession, session_id)
    if not session or not _owns(session, user, anon):
        raise HTTPException(status_code=404, detail="Watch session not found")
    return session


def _credit(session: WatchSession, *, position: float, duration: float, playing: bool, now: datetime) -> None:
    elapsed = max(0.0, (now - (aware(session.last_heartbeat_at) or now)).total_seconds())
    if playing:
        session.seconds_watched = round((session.seconds_watched or 0) + min(elapsed, HEARTBEAT_MAX_CREDIT_SECONDS), 2)
    if duration > 0:
        session.duration = duration
    session.max_position = max(session.max_position or 0, position)
    if session.duration and session.max_position >= 0.9 * session.duration:
        session.completed = True
    session.last_heartbeat_at = now


@router.post("/watch/{session_id}/heartbeat")
async def watch_heartbeat(session_id: str, payload: WatchHeartbeatRequest, request: Request, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> dict:
    session = await _owned_session(db, session_id, user, anon_from_request(request))
    if session.ended_at is not None:
        raise HTTPException(status_code=409, detail="Watch session has ended")
    if payload.position > payload.duration + POSITION_SLACK_SECONDS:
        raise HTTPException(status_code=422, detail="Position is beyond the video duration")
    now = utcnow()
    last = aware(session.last_heartbeat_at) or now
    # The first heartbeat (duration not yet known) may follow the start immediately.
    if session.duration is not None and (now - last).total_seconds() < HEARTBEAT_MIN_INTERVAL_SECONDS:
        raise HTTPException(status_code=429, detail="Heartbeats are limited to one every 2 seconds", headers={"Retry-After": "2"})
    _credit(session, position=payload.position, duration=payload.duration, playing=payload.playing, now=now)
    if payload.orientation:
        session.orientation = payload.orientation
    await db.commit()
    return {"status": "ok", "seconds_watched": session.seconds_watched, "completed": session.completed}


@router.post("/watch/{session_id}/end")
async def watch_end(session_id: str, request: Request, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Accepts application/json or text/plain (navigator.sendBeacon) bodies; the body may carry
    `anon_id` / `access_token` because beacons cannot send headers."""
    raw = await request.body()
    try:
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise TypeError
        payload = WatchEndRequest.model_validate(data)
    except (TypeError, ValueError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail="Invalid end payload") from exc
    if user is None and payload.access_token:
        user = await user_from_token(payload.access_token, db)
    anon = anon_from_request(request) or (payload.anon_id if payload.anon_id and ANON_ID.match(payload.anon_id) else None)
    session = await _owned_session(db, session_id, user, anon)
    if session.ended_at is None:
        now = utcnow()
        duration = payload.duration if payload.duration is not None else (session.duration or 0)
        if payload.position is not None and payload.position <= duration + POSITION_SLACK_SECONDS:
            _credit(session, position=payload.position, duration=duration, playing=payload.playing, now=now)
        session.ended_at = now
        await db.commit()
    return {"status": "ended", "seconds_watched": session.seconds_watched, "completed": session.completed}


@router.post("/reels/{reel_id}/open-external", status_code=201)
async def open_external(reel_id: str, request: Request, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    reel = await _visible_reel(db, reel_id)
    now = utcnow()
    db.add(WatchSession(reel_id=reel.id, user_id=user.id if user else None, anon_id=anon_from_request(request), started_at=now, last_heartbeat_at=now, ended_at=now, seconds_watched=0.0, device=EXTERNAL_OPEN_DEVICE))
    await db.commit()
    return {"status": "recorded", "url": reel.source_url}


# --- Analytics ---------------------------------------------------------------------------------

async def _analytics_scope(db: AsyncSession, user: User, organisation_id: str | None) -> bool:
    """True for admins; org analysts (or above) of the owning org get False; everyone else 403."""
    if user.role == "admin":
        return True
    if not organisation_id:
        raise HTTPException(status_code=403, detail="Organisation access required")
    await organisation_member(organisation_id, user.id, db, ANALYST_ROLES)
    return False


@router.get("/opportunities/{opportunity_id}/viewers")
async def get_opportunity_viewers(opportunity_id: str, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    item = await db.get(Opportunity, opportunity_id)
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    admin = await _analytics_scope(db, user, await opportunity_organisation_id(db, item))
    return await opportunity_viewers(db, opportunity_id, admin=admin, limit=limit, offset=offset)


@router.get("/reels/{reel_id}/viewers")
async def get_reel_viewers(reel_id: str, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    reel = await db.get(Reel, reel_id)
    if not reel:
        raise HTTPException(status_code=404, detail="Reel not found")
    admin = await _analytics_scope(db, user, reel.organisation_id)
    return await reel_viewers(db, reel_id, admin=admin, limit=limit, offset=offset)
