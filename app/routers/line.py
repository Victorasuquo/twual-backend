from datetime import datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Response,
)
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import quota, taxonomy
from .. import tracker as tracker_lib
from ..db import get_db
from ..dependencies import current_user
from ..models import (
    Lock,
    Move,
    MoveStep,
    Opportunity,
    OpportunityEvent,
    OpportunityFeedback,
    OpportunityStatus,
    OpportunitySubmission,
    OpportunityView,
    Organisation,
    RunnerProfile,
    TrustReport,
    User,
)
from ..schemas import (
    FeedbackRequest,
    LineResponse,
    MoveOpportunityBrief,
    MoveRequest,
    MoveResponse,
    MoveStepResponse,
    OpportunityEventCreate,
    OpportunityPage,
    OpportunityResponse,
    TrackerItem,
    TrackerResponse,
    TrailUpdate,
    TrustReportCreate,
    TrustReportResponse,
)
from ..services import fit_details, nationality_matches, profile_country
from ..text_safety import like_pattern
from .common import (
    MAX_PAGE,
    PageParams,
    load_organisations,
    opportunity_payload,
    paginate,
    record_line_event,
    teaser_payload,
)

router = APIRouter()

# The Line ranks in Python over at most this many SQL-filtered candidates, then paginates.
CANDIDATE_CAP = 500
QUOTA_DETAIL = "You have opened today's free opportunities. Upgrade to Twual Pro for unlimited access, or come back after midnight."


def _like(value: str) -> str:
    return like_pattern(value)


def visible_opportunities():
    """Published, still open, and not from a suspended organisation."""
    now = datetime.now(timezone.utc)
    return (
        select(Opportunity)
        .outerjoin(Organisation, Organisation.id == Opportunity.organisation_id)
        .where(
            Opportunity.status == OpportunityStatus.PUBLISHED,
            or_(Opportunity.deadline.is_(None), Opportunity.deadline > now),
            or_(Opportunity.organisation_id.is_(None), func.coalesce(Organisation.status, "") != "suspended"),
        )
    )


async def get_visible(db: AsyncSession, opportunity_id: str) -> Opportunity:
    item = await db.scalar(visible_opportunities().where(Opportunity.id == opportunity_id))
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return item


async def quota_denied(db: AsyncSession, user: User) -> JSONResponse:
    status = await quota.quota_status(db, user)
    return JSONResponse(status_code=402, content={"detail": QUOTA_DETAIL, "quota": status.as_dict()})


async def admit_one(db: AsyncSession, user: User, opportunity_id: str, source: str = "detail") -> bool:
    admitted = opportunity_id in await quota.admit(db, user, [opportunity_id], source)
    await db.commit()
    return admitted


async def may_engage(db: AsyncSession, user: User, opportunity_id: str) -> bool:
    """Lock/Move: allowed for anything the Runner was admitted to on any day, else it must be admitted now."""
    seen = await db.scalar(select(OpportunityView.id).where(OpportunityView.user_id == user.id, OpportunityView.opportunity_id == opportunity_id).limit(1))
    return bool(seen) or await admit_one(db, user, opportunity_id)


@router.get("/taxonomy")
async def get_taxonomy() -> dict:
    """Canonical categories, interest tags, stages, education levels and locations. Public."""
    return taxonomy.as_dict()


@router.get("/taxonomy/countries/{code}/regions")
async def get_country_regions(code: str, response: Response) -> dict:
    """States/regions of one country (ISO 3166-2 top level), for the onboarding location picker."""
    result = taxonomy.regions(code)
    if result is None:
        raise HTTPException(status_code=404, detail="Unknown country code")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return result


@router.get("/line", response_model=LineResponse)
async def line(
    category: str | None = Query(default=None, max_length=80),
    location: str | None = Query(default=None, max_length=120),
    search: str | None = Query(default=None, max_length=120),
    sort: str = Query(default="best_fit", pattern="^(best_fit|closing_soon|least_effort)$"),
    locked_only: bool = False,
    deadline_within_days: int | None = Query(default=None, ge=1, le=365),
    effort: str | None = Query(default=None, max_length=40),
    offset: int = Query(default=0, ge=0, le=CANDIDATE_CAP),
    limit: int = Query(default=MAX_PAGE, ge=1, le=MAX_PAGE),  # 20 per request; the app loads more on scroll
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> LineResponse:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    query = visible_opportunities().where(
        Opportunity.id.not_in(
            select(OpportunityFeedback.opportunity_id).where(OpportunityFeedback.user_id == user.id, OpportunityFeedback.action.in_(("dismiss", "not_relevant")))
        )
    )
    if locked_only:
        query = query.where(Opportunity.id.in_(select(Lock.opportunity_id).where(Lock.user_id == user.id)))
    if category and category.lower() != "all":
        slug = taxonomy.normalise_category(category)
        names = taxonomy.category_names(slug) if slug else [category.strip().lower()]
        query = query.where(func.lower(Opportunity.category).in_(names))
    if location and location.strip():
        query = query.where(Opportunity.location.ilike(_like(location), escape="\\"))
    if search and search.strip():
        pattern = _like(search)
        query = query.where(or_(Opportunity.title.ilike(pattern, escape="\\"), Opportunity.summary.ilike(pattern, escape="\\"), Opportunity.category.ilike(pattern, escape="\\")))
    if deadline_within_days:
        query = query.where(Opportunity.deadline.is_not(None), Opportunity.deadline <= datetime.now(timezone.utc) + timedelta(days=deadline_within_days))
    if sort == "closing_soon":
        query = query.order_by(Opportunity.deadline.is_(None), Opportunity.deadline.asc(), Opportunity.id)
    else:
        query = query.order_by(func.coalesce(Opportunity.published_at, Opportunity.created_at).desc(), Opportunity.id)
    rows = list((await db.scalars(query.limit(CANDIDATE_CAP))).all())
    if effort:
        rows = [item for item in rows if str(((item.fit_metadata or {}).get("effort") or {}).get("label", "")).lower() == effort.lower()]

    fits = {item.id: fit_details(profile, item) for item in rows}
    if sort == "best_fit":
        rows.sort(key=lambda item: fits[item.id].score, reverse=True)  # stable: recency breaks ties
    elif sort == "least_effort":
        rows.sort(key=lambda item: int(((item.fit_metadata or {}).get("effort") or {}).get("minutes") or 9999))
    page = rows[offset : offset + limit]
    next_offset = offset + limit if len(rows) > offset + limit else None

    page_ids = [item.id for item in page]
    admitted = await quota.admit(db, user, page_ids, "line") if page_ids else set()
    await db.commit()
    organisations = await load_organisations(db, page)
    locked_ids = set((await db.scalars(select(Lock.opportunity_id).where(Lock.user_id == user.id, Lock.opportunity_id.in_(page_ids)))).all()) if page_ids else set()
    items = [
        opportunity_payload(item, fit=fits[item.id], is_locked=item.id in locked_ids, organisation=organisations.get(item.organisation_id or ""))
        if item.id in admitted
        else teaser_payload(item, organisations.get(item.organisation_id or ""))
        for item in page
    ]
    status = await quota.quota_status(db, user)
    return LineResponse(items=items, quota=status.as_dict(), next_offset=next_offset)


@router.get("/line/quota")
async def line_quota(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    return (await quota.quota_status(db, user)).as_dict()


@router.get("/line/facets")
async def line_facets(_: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    base = visible_opportunities().subquery()
    categories = sorted({value for value in (await db.scalars(select(base.c.category).distinct().limit(200))).all() if value})
    locations = sorted({value for value in (await db.scalars(select(base.c.location).distinct().limit(200))).all() if value})
    total = await db.scalar(select(func.count()).select_from(base)) or 0
    metadata = (await db.scalars(select(base.c.fit_metadata).limit(CANDIDATE_CAP))).all()
    efforts = sorted({str((item or {}).get("effort", {}).get("label")) for item in metadata if (item or {}).get("effort")})
    return {"categories": categories, "locations": locations, "efforts": efforts, "total": total}


@router.get("/line/{opportunity_id}", response_model=OpportunityResponse, responses={402: {"description": "Daily free quota reached"}})
async def line_detail(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)):
    item = await get_visible(db, opportunity_id)
    if not await admit_one(db, user, item.id):
        return await quota_denied(db, user)
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    locked = await db.scalar(select(Lock.id).where(Lock.user_id == user.id, Lock.opportunity_id == item.id))
    organisations = await load_organisations(db, [item])
    return opportunity_payload(item, fit=fit_details(profile, item), is_locked=bool(locked), organisation=organisations.get(item.organisation_id or ""))


def _requirement_met(key: str, requirement: object, profile: RunnerProfile | None) -> bool | None:
    """True/False for requirements we can check against the profile, None for informational ones."""
    if requirement in (None, "", [], {}) or not profile:
        return None if requirement in (None, "", [], {}) else False
    if key in {"nationality", "nationalities", "countries", "country", "eligible_countries", "citizenship"}:
        return nationality_matches(requirement, profile)
    if key == "nigeria_eligible":
        return None if requirement is not False else profile_country(profile) != "nigeria"
    if key == "location":
        values = requirement if isinstance(requirement, list) else [requirement]
        here = (profile.location or "").lower()
        return bool(here) and any(str(value).lower() in here or here in str(value).lower() for value in values)
    if key in {"career_stage", "education_level"}:
        mine = profile.career_stage if key == "career_stage" else (profile.constraints or {}).get("education_level")
        if not mine:
            return False
        values = requirement if isinstance(requirement, list) else [requirement]
        return any(taxonomy.slugify(str(value)) == taxonomy.slugify(str(mine)) or str(mine).replace("-", " ") in str(value).lower() for value in values)
    return None


@router.get("/line/{opportunity_id}/eligibility", responses={402: {"description": "Daily free quota reached"}})
async def line_eligibility(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)):
    item = await get_visible(db, opportunity_id)
    if not await admit_one(db, user, item.id):
        return await quota_denied(db, user)
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    required = item.eligibility or {}
    matched: list[str] = []
    missing: list[str] = []
    for key, value in required.items():
        result = _requirement_met(key, value, profile)
        if result is True:
            matched.append(key)
        elif result is False:
            missing.append(key)
    return {"opportunity_id": opportunity_id, "matched": matched, "missing": missing, "requirements": required}


@router.get("/line/{opportunity_id}/media", responses={402: {"description": "Daily free quota reached"}})
async def line_media(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)):
    item = await get_visible(db, opportunity_id)
    if not await admit_one(db, user, item.id):
        return await quota_denied(db, user)
    return (item.fit_metadata or {}).get("media") or []


@router.post("/line/{opportunity_id}/impression", status_code=201)
async def line_impression(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    return await record_line_event(opportunity_id, "impression", user, db)


@router.post("/line/{opportunity_id}/share", status_code=201)
async def line_share(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    return await record_line_event(opportunity_id, "share", user, db)


@router.post("/opportunities/{opportunity_id}/lock", status_code=201, responses={402: {"description": "Daily free quota reached"}})
async def lock(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)):
    item = await get_visible(db, opportunity_id)
    if not await may_engage(db, user, item.id):
        return await quota_denied(db, user)
    existing = await db.scalar(select(Lock.id).where(Lock.user_id == user.id, Lock.opportunity_id == item.id))
    if not existing:
        db.add(Lock(user_id=user.id, opportunity_id=item.id))
        try:
            await db.commit()
        except IntegrityError:  # a concurrent request locked it first: same outcome
            await db.rollback()
    return {"status": "locked", "opportunity_id": item.id}


@router.get("/locker", response_model=OpportunityPage)
async def locker(page: PageParams = Depends(), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityPage:
    query = select(Opportunity).join(Lock, Lock.opportunity_id == Opportunity.id).where(Lock.user_id == user.id).order_by(Lock.created_at.desc(), Opportunity.id)
    items, next_offset, total = await paginate(db, query, page)
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    organisations = await load_organisations(db, items)
    return OpportunityPage(items=[opportunity_payload(item, fit=fit_details(profile, item), is_locked=True, organisation=organisations.get(item.organisation_id or "")) for item in items], next_offset=next_offset, total=total)


@router.delete("/opportunities/{opportunity_id}/lock", status_code=204)
async def unlock(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> None:
    lock_item = await db.scalar(select(Lock).where(Lock.user_id == user.id, Lock.opportunity_id == opportunity_id))
    if lock_item:
        await db.delete(lock_item)
        await db.commit()


def _move_response(move: Move, opportunity: Opportunity | None = None) -> MoveResponse:
    brief = MoveOpportunityBrief(id=opportunity.id, title=opportunity.title, category=opportunity.category, deadline=opportunity.deadline, share_code=opportunity.share_code) if opportunity else None
    return MoveResponse(
        id=move.id, opportunity_id=move.opportunity_id, status=move.status, notes=move.notes, updated_at=move.updated_at,
        remind_at=tracker_lib.aware(move.remind_at), checklist=tracker_lib.clean_checklist(move.checklist), opportunity=brief,
    )


@router.post("/opportunities/{opportunity_id}/move", response_model=MoveResponse, responses={402: {"description": "Daily free quota reached"}})
async def move(opportunity_id: str, payload: MoveRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)):
    item = await get_visible(db, opportunity_id)
    if not await may_engage(db, user, item.id):
        return await quota_denied(db, user)
    for attempt in range(2):
        existing = await db.scalar(select(Move).where(Move.user_id == user.id, Move.opportunity_id == item.id))
        changed = existing is None or existing.status != payload.status
        if existing:
            existing.status, existing.notes = payload.status, payload.notes
        else:
            existing = Move(user_id=user.id, opportunity_id=item.id, status=payload.status, notes=payload.notes, checklist=tracker_lib.seed_checklist(item))
            db.add(existing)
        if not existing.checklist:
            existing.checklist = tracker_lib.seed_checklist(item)
        try:
            await db.flush()
            if changed:
                db.add(MoveStep(move_id=existing.id, user_id=user.id, opportunity_id=item.id, status=payload.status, notes=payload.notes, created_at=datetime.now(timezone.utc)))
            await db.commit()
            break
        except IntegrityError:  # a concurrent request created the Move first: retry as an update
            await db.rollback()
            if attempt:
                raise
    await db.refresh(existing)
    return _move_response(existing, item)


@router.get("/trail", response_model=list[MoveResponse])
async def trail(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[MoveResponse]:
    rows = (await db.execute(
        select(Move, Opportunity).join(Opportunity, Opportunity.id == Move.opportunity_id).where(Move.user_id == user.id).order_by(Move.updated_at.desc()).limit(500)
    )).all()
    return [_move_response(move_item, opportunity) for move_item, opportunity in rows]


async def _tracker_rows(db: AsyncSession, user: User, opportunity_id: str | None = None) -> list[TrackerItem]:
    locks = select(Lock).where(Lock.user_id == user.id)
    moves = select(Move).where(Move.user_id == user.id)
    if opportunity_id:
        locks, moves = locks.where(Lock.opportunity_id == opportunity_id), moves.where(Move.opportunity_id == opportunity_id)
    lock_rows = {row.opportunity_id: row for row in (await db.scalars(locks.limit(1000))).all()}
    move_rows = {row.opportunity_id: row for row in (await db.scalars(moves.limit(1000))).all()}
    ids = set(lock_rows) | set(move_rows)
    if not ids:
        return []
    opportunities = list((await db.scalars(select(Opportunity).where(Opportunity.id.in_(ids)))).all())
    organisations = await load_organisations(db, opportunities)
    now = datetime.now(timezone.utc)
    items = [
        tracker_lib.tracker_item(item, lock_rows.get(item.id), move_rows.get(item.id), organisations.get(item.organisation_id or ""), now)
        for item in opportunities
    ]
    return sorted(items, key=tracker_lib.sort_key)


@router.get("/tracker", response_model=TrackerResponse)
async def tracker(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> TrackerResponse:
    """Everything the Runner has Locked or Moved, deadline soonest first. No quota cost:
    Lock and Move already required the opportunity to be admitted."""
    items = await _tracker_rows(db, user)
    return TrackerResponse(items=items, summary=tracker_lib.summarise(items))


@router.patch("/trail/{opportunity_id}", response_model=TrackerItem)
async def update_trail(opportunity_id: str, payload: TrailUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> TrackerItem:
    """Partial update of an existing Move. No quota check: the Move exists, so it was admitted."""
    move_item = await db.scalar(select(Move).where(Move.user_id == user.id, Move.opportunity_id == opportunity_id))
    if not move_item:
        raise HTTPException(status_code=404, detail="No Move for this opportunity")
    sent = payload.model_fields_set
    if "remind_at" in sent:
        remind_at = tracker_lib.validate_remind_at(payload.remind_at)
        if tracker_lib.aware(move_item.remind_at) != remind_at:
            move_item.remind_at, move_item.reminder_sent_at = remind_at, None
    if "checklist" in sent:
        move_item.checklist = tracker_lib.merge_checklist(move_item.checklist, payload.checklist or [])
    if "notes" in sent:
        move_item.notes = (payload.notes or "").strip() or None
    if "status" in sent and payload.status and payload.status != move_item.status:
        move_item.status = payload.status
        db.add(MoveStep(move_id=move_item.id, user_id=user.id, opportunity_id=opportunity_id, status=payload.status, notes=move_item.notes, created_at=datetime.now(timezone.utc)))
    await db.commit()
    [item] = await _tracker_rows(db, user, opportunity_id)
    return item


@router.get("/trail/{opportunity_id}/history", response_model=list[MoveStepResponse])
async def trail_history(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[MoveStepResponse]:
    steps = await db.scalars(
        select(MoveStep).where(MoveStep.user_id == user.id, MoveStep.opportunity_id == opportunity_id).order_by(MoveStep.created_at.asc(), MoveStep.id).limit(200)
    )
    return [MoveStepResponse(id=step.id, status=step.status, notes=step.notes, created_at=step.created_at) for step in steps.all()]


@router.post("/opportunities/{opportunity_id}/feedback", status_code=201)
async def feedback(opportunity_id: str, payload: FeedbackRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    if not await db.get(Opportunity, opportunity_id):
        raise HTTPException(status_code=404, detail="Opportunity not found")
    db.add(OpportunityFeedback(user_id=user.id, opportunity_id=opportunity_id, action=payload.action))
    await db.commit()
    return {"status": "recorded", "action": payload.action}


@router.post("/opportunities/{opportunity_id}/report", response_model=TrustReportResponse, status_code=201)
async def report_opportunity(opportunity_id: str, payload: TrustReportCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> TrustReportResponse:
    if not await db.get(Opportunity, opportunity_id):
        raise HTTPException(status_code=404, detail="Opportunity not found")
    report = TrustReport(opportunity_id=opportunity_id, user_id=user.id, reason=payload.reason, details=payload.details)
    db.add(report)
    await db.commit()
    await db.refresh(report)
    return TrustReportResponse.model_validate(report)


@router.post("/opportunities/{opportunity_id}/events", status_code=201)
async def opportunity_event(opportunity_id: str, payload: OpportunityEventCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    submission = await db.scalar(select(OpportunitySubmission).where(OpportunitySubmission.opportunity_id == opportunity_id))
    db.add(OpportunityEvent(opportunity_id=opportunity_id, organisation_id=submission.organisation_id if submission else item.organisation_id, user_id=user.id, event_type=payload.event_type, metadata_json=payload.metadata))
    await db.commit()
    return {"status": "recorded"}
