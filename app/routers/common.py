"""Shared helpers for the API routers."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import (
    HTTPException,
    Query,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (
    ActionToken,
    AuditLog,
    IngestionCandidate,
    Opportunity,
    OpportunityEvent,
    OpportunityStatus,
    OpportunitySubmission,
    Organisation,
    OrganisationMembership,
    Resume,
    RunnerProfile,
    SheetSyncRow,
    SheetSyncRun,
    User,
)
from ..schemas import (
    LineTeaser,
    OnboardingResponse,
    OpportunityResponse,
    ResumeResponse,
    SheetSyncRowResponse,
    SheetSyncRunResponse,
)
from ..services import FitResult, fit_details
from ..storage import public_url

MAX_RESUME_BYTES = 5 * 1024 * 1024


FREE_EMAIL_DOMAINS = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"}


def issue_action_token(user_id: str, kind: str, db: AsyncSession) -> str:
    raw = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw.encode()).hexdigest()

    db.add(ActionToken(user_id=user_id, token_hash=token_hash, kind=kind, expires_at=datetime.now(timezone.utc) + timedelta(hours=1)))
    return raw


def is_expired(value: datetime) -> bool:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value < datetime.now(timezone.utc)


def organisation_brief(org: Organisation | None) -> dict | None:
    if not org:
        return None
    return {"id": org.id, "name": org.name, "slug": org.slug, "logo_url": public_url(org.logo_key), "verified": bool(org.verified)}


async def load_organisations(db: AsyncSession, items: list[Opportunity]) -> dict[str, Organisation]:
    ids = {item.organisation_id for item in items if item.organisation_id}
    if not ids:
        return {}
    return {org.id: org for org in (await db.scalars(select(Organisation).where(Organisation.id.in_(ids)))).all()}


def _initials(value: str) -> str:
    return "".join(part[0] for part in value.split() if part)[:2].upper() or "TW"


def opportunity_payload(
    item: Opportunity,
    *,
    score: int | None = None,
    reason: str | None = None,
    is_locked: bool = False,
    organisation: Organisation | None = None,
    fit: FitResult | None = None,
) -> OpportunityResponse:
    """Turn the flexible opportunity metadata store into a stable Line card contract."""
    metadata = item.fit_metadata or {}
    deadline = item.deadline
    if deadline and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    if not deadline:
        deadline_status = "open"
    elif is_expired(deadline):
        deadline_status = "expired"
    elif (deadline - datetime.now(timezone.utc)).total_seconds() <= 72 * 3600:
        deadline_status = "closing_soon"
    else:
        deadline_status = "open"
    effort = metadata.get("effort") or {"label": "Standard", "minutes": None}
    value = metadata.get("value") or {"label": ", ".join(item.benefits or []) or "Opportunity benefits"}
    where = metadata.get("where") or {"label": item.location, "mode": "Remote" if "remote" in item.location.lower() else "In person"}
    org = organisation_brief(organisation)
    if org:
        source = {"name": org["name"], "tier": "Verified Source" if org["verified"] else item.verification_label, "initials": _initials(org["name"]), "logo": org["logo_url"]}
    else:
        source = dict(metadata.get("source") or {})
        name = source.get("name") or metadata.get("source_name") or metadata.get("provider") or "Twual Source"
        source = {**source, "name": name, "tier": source.get("tier") or item.verification_label, "initials": source.get("initials") or _initials(name)}
    if fit is not None:
        score, reason = fit.score, fit.reason
    return OpportunityResponse(
        id=item.id,
        title=item.title,
        summary=item.summary,
        category=item.category,
        location=item.location,
        application_url=item.application_url,
        source_url=item.source_url,
        deadline=deadline,
        benefits=item.benefits or [],
        eligibility=item.eligibility or {},
        status=item.status,
        verification_label=item.verification_label,
        fit_score=score,
        fit_reason=reason,
        subcategory=metadata.get("subcategory"),
        source=source,
        media=metadata.get("media") or [],
        deadline_status=deadline_status,
        effort=effort,
        value=value,
        where=where,
        level=metadata.get("level"),
        required_documents=metadata.get("required_documents") or [],
        application_steps=metadata.get("application_steps") or [],
        matched_factors=fit.matched_factors if fit is not None else metadata.get("matched_factors") or [],
        missing_requirements=fit.missing_requirements if fit is not None else metadata.get("missing_requirements") or [],
        is_locked=is_locked,
        share_code=item.share_code,
        sponsored=bool(item.sponsored),
        published_at=item.published_at,
        organisation=org,
    )


def title_hint(title: str) -> str:
    words = title.split()
    return " ".join(words[:2]) + ("…" if len(words) > 2 else "")


def teaser_payload(item: Opportunity, organisation: Organisation | None = None) -> LineTeaser:
    """What a free Runner sees for an opportunity beyond today's quota: no summary, links or eligibility."""
    deadline = item.deadline
    if deadline and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    org = {"name": organisation.name, "logo_url": public_url(organisation.logo_key)} if organisation else None
    return LineTeaser(id=item.id, category=item.category, location=item.location, deadline=deadline, organisation=org, title_hint=title_hint(item.title))


def sheet_sync_run_payload(run: SheetSyncRun) -> SheetSyncRunResponse:
    return SheetSyncRunResponse(
        id=run.id,
        spreadsheet_id=run.spreadsheet_id,
        source_url=run.source_url,
        sheet_name=run.sheet_name,
        status=run.status,
        total_rows=run.total_rows,
        candidate_rows=run.candidate_rows,
        rejected_rows=run.rejected_rows,
        duplicate_rows=run.duplicate_rows,
        warning_rows=run.warning_rows,
        error_message=run.error_message,
        started_at=run.started_at,
        completed_at=run.completed_at,
    )


def sheet_sync_row_payload(row: SheetSyncRow) -> SheetSyncRowResponse:
    return SheetSyncRowResponse(
        id=row.id,
        run_id=row.run_id,
        row_number=row.row_number,
        sheet_record_id=row.sheet_record_id,
        dedupe_key=row.dedupe_key,
        title=row.title,
        provider=row.provider,
        status=row.status,
        candidate_id=row.candidate_id,
        image_url=row.image_url,
        normalized_data=row.normalized_data or {},
        validation_errors=row.validation_errors or [],
        warnings=row.warnings or [],
    )


async def publish_ingestion_candidate(candidate: IngestionCandidate, user: User, db: AsyncSession) -> Opportunity:
    """Publish one already-reviewed candidate through the existing Trustcore gate."""
    if candidate.deadline and is_expired(candidate.deadline):
        raise HTTPException(status_code=422, detail="Expired opportunities cannot be published")
    existing = await db.scalar(select(Opportunity).where(Opportunity.source_url == candidate.source_url, Opportunity.title == candidate.title))
    if existing:
        candidate.duplicate_of = existing.id
        candidate.status = "duplicate"
        raise HTTPException(status_code=409, detail="Candidate duplicates an existing opportunity")
    metadata = dict(candidate.extraction or {})
    metadata.update({"extraction_confidence": candidate.confidence, "raw_snapshot_ref": candidate.raw_snapshot_ref})
    item = Opportunity(
        title=candidate.title,
        summary=candidate.summary,
        category=candidate.category,
        location=candidate.location,
        application_url=candidate.application_url,
        source_url=candidate.source_url,
        deadline=candidate.deadline,
        benefits=candidate.benefits,
        eligibility=candidate.eligibility,
        status=OpportunityStatus.PUBLISHED,
        verification_label="Official Source",
        fit_metadata=metadata,
    )
    db.add(item)
    candidate.status = "approved"
    db.add(AuditLog(actor_id=user.id, action="ingestion_candidate.approved", entity_type="ingestion_candidate", entity_id=candidate.id, metadata_json={"opportunity_title": candidate.title, "origin": metadata.get("origin", "ingestion")}))
    await db.flush()
    return item


async def organisation_member(organisation_id: str, user_id: str, db: AsyncSession, roles: set[str] | None = None) -> OrganisationMembership:
    query = select(OrganisationMembership).where(
        OrganisationMembership.organisation_id == organisation_id,
        OrganisationMembership.user_id == user_id,
        OrganisationMembership.active.is_(True),
    )
    membership = await db.scalar(query)
    if not membership or (roles and membership.role not in roles):
        raise HTTPException(status_code=403, detail="Organisation access required")
    return membership


def profile_completion(profile: RunnerProfile) -> int:
    fields = [profile.nationality, profile.location, profile.career_stage, profile.interests, profile.skills]
    return round(sum(bool(value) for value in fields) / len(fields) * 100)


def profile_payload(profile: RunnerProfile | None) -> dict | None:
    if not profile:
        return None
    return {
        "id": profile.id,
        "nationality": profile.nationality,
        "location": profile.location,
        "career_stage": profile.career_stage,
        "education_level": (profile.constraints or {}).get("education_level"),
        "interests": profile.interests or [],
        "skills": profile.skills or [],
        "constraints": profile.constraints or {},
        "completion_percent": profile.completion_percent or 0,
    }


def apply_profile_update(profile: RunnerProfile, values: dict) -> None:
    """Set only the provided fields; education_level lives in constraints (no schema change)."""
    constraints = dict(profile.constraints or {})
    if "constraints" in values:
        previous_education = constraints.get("education_level")
        constraints = dict(values.pop("constraints") or {})
        if previous_education and "education_level" not in constraints:
            constraints["education_level"] = previous_education
    if "education_level" in values:
        education = values.pop("education_level")
        if education:
            constraints["education_level"] = education
        else:
            constraints.pop("education_level", None)
    profile.constraints = constraints
    for field, value in values.items():
        if field in {"interests", "skills"}:
            value = value or []
        setattr(profile, field, value)
    profile.completion_percent = profile_completion(profile)


async def onboarding_payload(user: User, db: AsyncSession) -> OnboardingResponse:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    profile = profile or RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={}, completion_percent=0)
    missing: list[str] = []
    if not profile.nationality:
        missing.append("nationality")
    if not profile.location:
        missing.append("location")
    if not profile.career_stage:
        missing.append("career_stage")
    if not profile.interests:
        missing.append("interests")
    latest = await db.scalar(select(Resume).where(Resume.user_id == user.id).order_by(Resume.created_at.desc()))
    return OnboardingResponse(
        completion_percent=profile.completion_percent or 0,
        nationality=profile.nationality,
        location=profile.location,
        career_stage=profile.career_stage,
        education_level=(profile.constraints or {}).get("education_level"),
        missing_fields=missing,
        can_enter_line=not missing,
        interests=profile.interests or [],
        skills=profile.skills or [],
        constraints=profile.constraints or {},
        latest_resume=ResumeResponse.model_validate(latest) if latest else None,
    )


async def record_line_event(opportunity_id: str, event_type: str, user: User, db: AsyncSession, metadata: dict | None = None) -> dict[str, str]:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED or (item.deadline and is_expired(item.deadline)):
        raise HTTPException(status_code=404, detail="Opportunity not found")
    submission = await db.scalar(select(OpportunitySubmission).where(OpportunitySubmission.opportunity_id == opportunity_id))
    db.add(OpportunityEvent(
        opportunity_id=opportunity_id,
        organisation_id=submission.organisation_id if submission else item.organisation_id,
        user_id=user.id,
        event_type=event_type,
        metadata_json=metadata or {},
    ))
    await db.commit()
    return {"status": "recorded", "opportunity_id": opportunity_id, "event_type": event_type}


def fit_reason(profile: RunnerProfile | None, item: Opportunity, score: int | None = None) -> str:
    """Kept for existing callers; the reason now comes from the taxonomy-aware ranker."""
    return fit_details(profile, item).reason


# --- Pagination -------------------------------------------------------------------------------------
# No list endpoint returns more than MAX_PAGE rows per request: the app asks for the next page as the
# user scrolls. This keeps one request from pulling the whole catalogue.
MAX_PAGE = 20


class PageParams:
    def __init__(self, offset: int = Query(default=0, ge=0, le=100_000), limit: int = Query(default=MAX_PAGE, ge=1, le=MAX_PAGE)) -> None:
        self.offset = offset
        self.limit = limit


async def paginate(db: AsyncSession, query, page: PageParams, *, count: bool = True) -> tuple[list, int | None, int | None]:
    """(rows, next_offset, total) for an ordered SELECT. Reads one extra row to know if more exist."""
    rows = list((await db.scalars(query.offset(page.offset).limit(page.limit + 1))).all())
    next_offset = page.offset + page.limit if len(rows) > page.limit else None
    total = await db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) if count else None
    return rows[: page.limit], next_offset, total
