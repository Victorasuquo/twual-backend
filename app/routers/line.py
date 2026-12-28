from datetime import datetime, timezone

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..dependencies import current_user
from ..models import (
    Lock,
    Move,
    Opportunity,
    OpportunityEvent,
    OpportunityFeedback,
    OpportunityStatus,
    OpportunitySubmission,
    RunnerProfile,
    TrustReport,
    User,
)
from ..schemas import (
    FeedbackRequest,
    MoveRequest,
    MoveResponse,
    OpportunityEventCreate,
    OpportunityResponse,
    TrustReportCreate,
    TrustReportResponse,
)
from ..services import ranked_opportunities
from .common import fit_reason, is_expired, opportunity_payload, record_line_event

router = APIRouter()


@router.get("/line", response_model=list[OpportunityResponse])
async def line(
    category: str | None = None,
    location: str | None = None,
    search: str | None = None,
    sort: str = Query(default="best_fit", pattern="^(best_fit|closing_soon|least_effort)$"),
    locked_only: bool = False,
    deadline_within_days: int | None = Query(default=None, ge=1, le=365),
    effort: str | None = None,
    offset: int = Query(default=0, ge=0, le=10000),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> list[OpportunityResponse]:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    rows = await ranked_opportunities(db, profile)
    locked_ids = set((await db.scalars(select(Lock.opportunity_id).where(Lock.user_id == user.id))).all())
    hidden_ids = set(
        (
            await db.scalars(
                select(OpportunityFeedback.opportunity_id).where(
                    OpportunityFeedback.user_id == user.id,
                    OpportunityFeedback.action.in_(("dismiss", "not_relevant")),
                )
            )
        ).all()
    )
    needle = search.lower().strip() if search else None
    now = datetime.now(timezone.utc)
    if sort == "closing_soon":
        rows = sorted(rows, key=lambda row: row[0].deadline or datetime.max.replace(tzinfo=timezone.utc))
    elif sort == "least_effort":
        rows = sorted(rows, key=lambda row: int((row[0].fit_metadata or {}).get("effort", {}).get("minutes") or 9999))
    filtered = [
        (item, score)
        for item, score in rows
        if item.id not in hidden_ids
        and (not locked_only or item.id in locked_ids)
        and (not category or item.category.lower() == category.lower())
        and (not location or location.lower() in item.location.lower())
        and (not needle or needle in f"{item.title} {item.summary} {item.category}".lower())
        and (not effort or str((item.fit_metadata or {}).get("effort", {}).get("label", "")).lower() == effort.lower())
        and (not deadline_within_days or not item.deadline or ((item.deadline.replace(tzinfo=timezone.utc) if item.deadline.tzinfo is None else item.deadline) - now).total_seconds() <= deadline_within_days * 86400)
    ][offset : offset + limit]
    return [
        opportunity_payload(item, score=score, reason=fit_reason(profile, item, score), is_locked=item.id in locked_ids)
        for item, score in filtered
    ]


@router.get("/line/facets")
async def line_facets(_: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    rows = (await db.scalars(select(Opportunity).where(Opportunity.status == OpportunityStatus.PUBLISHED))).all()
    categories = sorted({item.category for item in rows})
    locations = sorted({item.location for item in rows})
    efforts = sorted({str((item.fit_metadata or {}).get("effort", {}).get("label")) for item in rows if (item.fit_metadata or {}).get("effort")})
    return {"categories": categories, "locations": locations, "efforts": efforts, "total": len(rows)}


@router.get("/line/{opportunity_id}", response_model=OpportunityResponse)
async def line_detail(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED or (item.deadline and is_expired(item.deadline)):
        raise HTTPException(status_code=404, detail="Opportunity not found")
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    locked = await db.scalar(select(Lock).where(Lock.user_id == user.id, Lock.opportunity_id == item.id))
    score = 0
    if profile:
        for ranked_item, ranked_score in await ranked_opportunities(db, profile):
            if ranked_item.id == item.id:
                score = ranked_score
                break
    return opportunity_payload(item, score=score, reason=fit_reason(profile, item, score), is_locked=bool(locked))


@router.get("/line/{opportunity_id}/eligibility")
async def line_eligibility(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    item = await db.get(Opportunity, opportunity_id)
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    if not item or item.status != OpportunityStatus.PUBLISHED:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    required = item.eligibility or {}
    matched = []
    missing = []
    for key, value in required.items():
        profile_value = getattr(profile, key, None) if profile else None
        if profile_value and (not value or str(value).lower() in str(profile_value).lower()):
            matched.append(key)
        else:
            missing.append(key)
    return {"opportunity_id": opportunity_id, "matched": matched, "missing": missing, "requirements": required}


@router.get("/line/{opportunity_id}/media")
async def line_media(opportunity_id: str, _: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return (item.fit_metadata or {}).get("media") or []


@router.post("/line/{opportunity_id}/impression", status_code=201)
async def line_impression(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    return await record_line_event(opportunity_id, "impression", user, db)


@router.post("/line/{opportunity_id}/share", status_code=201)
async def line_share(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    return await record_line_event(opportunity_id, "share", user, db)


@router.get("/opportunities", response_model=list[OpportunityResponse])
async def opportunities(db: AsyncSession = Depends(get_db)) -> list[OpportunityResponse]:
    result = await db.scalars(select(Opportunity).where(Opportunity.status == OpportunityStatus.PUBLISHED).order_by(Opportunity.created_at.desc()))
    return [opportunity_payload(item) for item in result.all()]


@router.get("/opportunities/{opportunity_id}", response_model=OpportunityResponse)
async def opportunity(opportunity_id: str, db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return opportunity_payload(item)


@router.post("/opportunities/{opportunity_id}/lock", status_code=201)
async def lock(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    existing = await db.scalar(select(Lock).where(Lock.user_id == user.id, Lock.opportunity_id == item.id))
    if not existing:
        db.add(Lock(user_id=user.id, opportunity_id=item.id))
        await db.commit()
    return {"status": "locked", "opportunity_id": item.id}


@router.get("/locker", response_model=list[OpportunityResponse])
async def locker(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[OpportunityResponse]:
    result = await db.execute(
        select(Opportunity).join(Lock, Lock.opportunity_id == Opportunity.id).where(Lock.user_id == user.id).order_by(Lock.created_at.desc())
    )
    return [opportunity_payload(item, is_locked=True) for item in result.scalars().all()]


@router.delete("/opportunities/{opportunity_id}/lock", status_code=204)
async def unlock(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> None:
    lock_item = await db.scalar(select(Lock).where(Lock.user_id == user.id, Lock.opportunity_id == opportunity_id))
    if lock_item:
        await db.delete(lock_item)
        await db.commit()


@router.post("/opportunities/{opportunity_id}/move", response_model=MoveResponse)
async def move(opportunity_id: str, payload: MoveRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> MoveResponse:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    existing = await db.scalar(select(Move).where(Move.user_id == user.id, Move.opportunity_id == opportunity_id))
    if existing:
        existing.status, existing.notes = payload.status, payload.notes
    else:
        existing = Move(user_id=user.id, opportunity_id=opportunity_id, status=payload.status, notes=payload.notes)
        db.add(existing)
    await db.commit()
    await db.refresh(existing)
    return MoveResponse(id=existing.id, opportunity_id=existing.opportunity_id, status=existing.status, notes=existing.notes)


@router.get("/trail", response_model=list[MoveResponse])
async def trail(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[MoveResponse]:
    result = await db.scalars(select(Move).where(Move.user_id == user.id).order_by(Move.updated_at.desc()))
    return [MoveResponse(id=item.id, opportunity_id=item.opportunity_id, status=item.status, notes=item.notes) for item in result.all()]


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
