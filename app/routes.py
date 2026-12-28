import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import PlainTextResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .backups import backup_manifest_status
from .billing import apply_provider_event, process_payment_event_by_id
from .config import get_settings
from .db import database_ready, get_db
from .dependencies import admin_user, current_user
from .ingestion import content_hash, extract_opportunity, fetch_source, persist_raw_snapshot
from .malware import scan_upload
from .models import (
    ActionToken,
    AuditLog,
    BillingCheckoutSession,
    BillingPayment,
    BillingPlan,
    EmailDelivery,
    EmailPreference,
    Entitlement,
    IngestionCandidate,
    IngestionSource,
    Lock,
    Move,
    Notification,
    Opportunity,
    OpportunityEvent,
    OpportunityFeedback,
    OpportunityMedia,
    OpportunityStatus,
    OpportunitySubmission,
    Organisation,
    OrganisationEvidence,
    OrganisationInvitation,
    OrganisationMembership,
    OrganisationVerification,
    PaymentEvent,
    Resume,
    RunnerProfile,
    SheetSyncRow,
    SheetSyncRun,
    Subscription,
    TrustReport,
    TwualOpenSeat,
    User,
)
from .mongo import mongo_ready
from .observability import metrics_payload
from .providers import PaystackProvider, send_resend_email, verify_paystack_signature
from .redis_client import redis_ready
from .schemas import (
    AccountDeletionRequest,
    ActionTokenRequest,
    BillingAdminHealthResponse,
    BillingCheckoutRequest,
    BillingCheckoutResponse,
    BillingCheckoutStatusResponse,
    BillingPaymentResponse,
    BillingPlanResponse,
    BillingSummaryResponse,
    EmailPreferenceUpdate,
    FeedbackRequest,
    IngestionCandidateResponse,
    IngestionSourceCreate,
    LoginRequest,
    MoveRequest,
    MoveResponse,
    NotificationResponse,
    OnboardingResponse,
    OnboardingUpdate,
    OpportunityCreate,
    OpportunityEventCreate,
    OpportunityResponse,
    OrganisationCreate,
    OrganisationEvidenceCreate,
    OrganisationInviteCreate,
    ProfileUpdate,
    RefreshRequest,
    RegisterRequest,
    ResumeResponse,
    SheetSyncConfigResponse,
    SheetSyncRowResponse,
    SheetSyncRunDetailResponse,
    SheetSyncRunResponse,
    SourceOpportunityUpdate,
    SubscriptionResponse,
    TokenResponse,
    TrustReportCreate,
    TrustReportResponse,
    TwualOpenAllocateRequest,
    TwualOpenSeatCreate,
)
from .security import (
    create_access_token,
    create_refresh_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from .services import ranked_opportunities
from .sheet_sync import candidate_fields, fetch_public_csv, parse_csv, public_csv_url
from .storage import store_private_object, uses_remote_storage

router = APIRouter()
MAX_RESUME_BYTES = 5 * 1024 * 1024
FREE_EMAIL_DOMAINS = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"}


def issue_action_token(user_id: str, kind: str, db: AsyncSession) -> str:
    raw = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    from datetime import timedelta

    db.add(ActionToken(user_id=user_id, token_hash=token_hash, kind=kind, expires_at=datetime.now(timezone.utc) + timedelta(hours=1)))
    return raw


def is_expired(value: datetime) -> bool:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value < datetime.now(timezone.utc)


def opportunity_payload(item: Opportunity, *, score: int | None = None, reason: str | None = None, is_locked: bool = False) -> OpportunityResponse:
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
    source = metadata.get("source") or {"name": metadata.get("source_name", "Twual Source"), "tier": item.verification_label, "initials": "TS"}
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
        matched_factors=metadata.get("matched_factors") or [],
        missing_requirements=metadata.get("missing_requirements") or [],
        is_locked=is_locked,
    )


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


@router.get("/health")
async def health() -> dict[str, str]:
    postgres = await database_ready()
    mongo = await mongo_ready() if get_settings().mongodb_url else False
    redis = await redis_ready()
    remote_required = get_settings().require_remote_databases or get_settings().app_env == "production"
    ready = postgres and (mongo or not remote_required) and (redis or not remote_required)
    return {"status": "ok" if ready else "degraded", "service": "twual-api", "postgres": "ok" if postgres else "down", "mongo": "ok" if mongo else "down", "redis": "ok" if redis else "down"}


@router.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok", "service": "twual-api"}


@router.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
async def metrics() -> PlainTextResponse:
    if not get_settings().metrics_enabled:
        raise HTTPException(status_code=404, detail="Metrics disabled")
    payload, content_type = metrics_payload()
    return PlainTextResponse(payload.decode("utf-8"), media_type=content_type.split(";", 1)[0])


@router.get("/health/ready")
async def ready() -> dict[str, str]:
    result = await health()
    if result["status"] != "ok":
        raise HTTPException(status_code=503, detail=result)
    return result


@router.post("/auth/register", response_model=TokenResponse, status_code=201)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    existing = await db.scalar(select(User).where(User.email == payload.email.lower()))
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    user = User(email=payload.email.lower(), full_name=payload.full_name, password_hash=hash_password(payload.password))
    db.add(user)
    await db.flush()
    db.add(RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={}))
    verification_token = issue_action_token(user.id, "email_verification", db)
    await db.commit()
    return TokenResponse(
        access_token=create_access_token(user.id, user.role),
        refresh_token=create_refresh_token(user.id, user.role),
        verification_token=verification_token if get_settings().app_env == "development" else None,
    )


@router.post("/auth/login", response_model=TokenResponse)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    user = await db.scalar(select(User).where(User.email == payload.email.lower()))
    if not user or not user.password_hash or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return TokenResponse(access_token=create_access_token(user.id, user.role), refresh_token=create_refresh_token(user.id, user.role))


@router.post("/auth/refresh", response_model=TokenResponse)
async def refresh(payload: RefreshRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    try:
        claims = decode_access_token(payload.refresh_token)
        if claims.get("type") != "refresh":
            raise ValueError("wrong token type")
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid refresh token") from exc
    user = await db.get(User, claims.get("sub"))
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return TokenResponse(access_token=create_access_token(user.id, user.role), refresh_token=create_refresh_token(user.id, user.role))


@router.post("/auth/verify-email")
async def verify_email(payload: ActionTokenRequest, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    token_hash = hashlib.sha256(payload.token.encode()).hexdigest()
    token = await db.scalar(select(ActionToken).where(ActionToken.token_hash == token_hash, ActionToken.kind == "email_verification"))
    if not token or token.used_at or is_expired(token.expires_at):
        raise HTTPException(status_code=400, detail="Invalid or expired verification token")
    user = await db.get(User, token.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.email_verified = True
    token.used_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "verified"}


@router.post("/auth/request-password-reset")
async def request_password_reset(payload: dict[str, str], db: AsyncSession = Depends(get_db)) -> dict[str, str | None]:
    user = await db.scalar(select(User).where(User.email == payload.get("email", "").lower()))
    response: dict[str, str | None] = {"status": "accepted", "reset_token": None}
    if user:
        response["reset_token"] = issue_action_token(user.id, "password_reset", db) if get_settings().app_env == "development" else None
        await db.commit()
    return response


@router.post("/auth/confirm-password-reset")
async def confirm_password_reset(payload: dict[str, str], db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    token_hash = hashlib.sha256(payload.get("token", "").encode()).hexdigest()
    action = await db.scalar(select(ActionToken).where(ActionToken.token_hash == token_hash, ActionToken.kind == "password_reset"))
    if not action or action.used_at or is_expired(action.expires_at):
        raise HTTPException(status_code=400, detail="Invalid or expired reset token")
    user = await db.get(User, action.user_id)
    if not user or len(payload.get("password", "")) < 8:
        raise HTTPException(status_code=400, detail="A valid password is required")
    user.password_hash = hash_password(payload["password"])
    action.used_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "password_updated"}


@router.get("/auth/google/start")
async def google_start() -> dict[str, str]:
    """Expose an explicit configuration boundary until Google credentials are supplied."""
    from .config import get_settings

    settings = get_settings()
    if not settings.google_client_id:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured")
    return {"status": "configured", "message": "Complete the server-side OIDC callback configuration before launch"}


@router.get("/me")
async def me(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "profile": {
            "id": profile.id,
            "nationality": profile.nationality,
            "location": profile.location,
            "career_stage": profile.career_stage,
            "interests": profile.interests,
            "skills": profile.skills,
            "constraints": profile.constraints,
            "completion_percent": profile.completion_percent,
        } if profile else None,
    }


@router.patch("/me")
async def update_me(payload: ProfileUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    if not profile:
        profile = RunnerProfile(user_id=user.id)
        db.add(profile)
    for field, value in payload.model_dump().items():
        setattr(profile, field, value)
    fields = [profile.nationality, profile.location, profile.career_stage, profile.interests, profile.skills]
    profile.completion_percent = round(sum(bool(value) for value in fields) / len(fields) * 100)
    await db.commit()
    return {
        "profile": {
            "id": profile.id,
            "nationality": profile.nationality,
            "location": profile.location,
            "career_stage": profile.career_stage,
            "interests": profile.interests,
            "skills": profile.skills,
            "constraints": profile.constraints,
            "completion_percent": profile.completion_percent,
        }
    }


async def onboarding_payload(user: User, db: AsyncSession) -> OnboardingResponse:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    profile = profile or RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={})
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
        completion_percent=profile.completion_percent,
        missing_fields=missing,
        can_enter_line=not missing,
        interests=profile.interests or [],
        skills=profile.skills or [],
        constraints=profile.constraints or {},
        latest_resume=ResumeResponse.model_validate(latest) if latest else None,
    )


@router.get("/me/onboarding", response_model=OnboardingResponse)
async def get_onboarding(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OnboardingResponse:
    return await onboarding_payload(user, db)


@router.patch("/me/onboarding", response_model=OnboardingResponse)
async def update_onboarding(payload: OnboardingUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OnboardingResponse:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    if not profile:
        profile = RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={})
        db.add(profile)
    if payload.profile:
        for field, value in payload.profile.model_dump(exclude_unset=True).items():
            setattr(profile, field, value)
    if payload.constraints is not None:
        profile.constraints = payload.constraints
    fields = [profile.nationality, profile.location, profile.career_stage, profile.interests, profile.skills]
    profile.completion_percent = round(sum(bool(value) for value in fields) / len(fields) * 100)
    await db.commit()
    return await onboarding_payload(user, db)


@router.post("/me/resume", response_model=ResumeResponse, status_code=201)
async def upload_resume(file: UploadFile = File(...), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> ResumeResponse:
    allowed = {"application/pdf", "application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "text/plain"}
    if file.content_type not in allowed:
        raise HTTPException(status_code=415, detail="Upload a PDF, DOC, DOCX, or text CV")
    content = await file.read(MAX_RESUME_BYTES + 1)
    if len(content) > MAX_RESUME_BYTES:
        raise HTTPException(status_code=413, detail="CV must be 5MB or smaller")
    try:
        await scan_upload(content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The uploaded CV failed malware scanning") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="CV scanning is temporarily unavailable") from exc
    storage_key = f"{user.id}/{secrets.token_urlsafe(12)}-{Path(file.filename or 'resume').name}"
    await store_private_object(storage_key, content, file.content_type)
    resume = Resume(user_id=user.id, filename=Path(file.filename or "resume").name, storage_key=storage_key, mime_type=file.content_type, size_bytes=len(content), parse_status="queued")
    db.add(resume)
    await db.commit()
    await db.refresh(resume)
    return ResumeResponse.model_validate(resume)


@router.post("/me/resume/{resume_id}/parse", response_model=ResumeResponse)
async def parse_resume(resume_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> ResumeResponse:
    resume = await db.scalar(select(Resume).where(Resume.id == resume_id, Resume.user_id == user.id))
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")
    resume.parse_status = "needs_review"
    resume.extracted_facts = {"message": "CV received. Review and confirm these facts before they affect matching.", "skills": [], "education": [], "experience": []}
    await db.commit()
    await db.refresh(resume)
    return ResumeResponse.model_validate(resume)


@router.get("/me/resumes", response_model=list[ResumeResponse])
async def resumes(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[ResumeResponse]:
    result = await db.scalars(select(Resume).where(Resume.user_id == user.id).order_by(Resume.created_at.desc()))
    return [ResumeResponse.model_validate(item) for item in result.all()]


@router.get("/me/export")
async def export_account_data(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Return the Runner's portable personal data export."""
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    locks = (await db.scalars(select(Lock).where(Lock.user_id == user.id))).all()
    moves = (await db.scalars(select(Move).where(Move.user_id == user.id))).all()
    feedback = (await db.scalars(select(OpportunityFeedback).where(OpportunityFeedback.user_id == user.id))).all()
    preferences = await db.scalar(select(EmailPreference).where(EmailPreference.user_id == user.id))
    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "user": {"id": user.id, "email": user.email, "full_name": user.full_name, "created_at": user.created_at.isoformat()},
        "profile": {"nationality": profile.nationality, "location": profile.location, "career_stage": profile.career_stage, "interests": profile.interests, "skills": profile.skills, "constraints": profile.constraints} if profile else None,
        "locks": [{"opportunity_id": item.opportunity_id, "created_at": item.created_at.isoformat()} for item in locks],
        "moves": [{"opportunity_id": item.opportunity_id, "status": item.status, "notes": item.notes, "created_at": item.created_at.isoformat()} for item in moves],
        "feedback": [{"opportunity_id": item.opportunity_id, "action": item.action, "created_at": item.created_at.isoformat()} for item in feedback],
        "email_preferences": {"transactional": preferences.transactional, "opportunity_digest": preferences.opportunity_digest, "deadline_reminders": preferences.deadline_reminders, "source_updates": preferences.source_updates} if preferences else None,
    }


@router.delete("/me", status_code=204)
async def delete_account(payload: AccountDeletionRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> None:
    """Redact personal data while retaining minimum financial/audit records."""
    for model in (ActionToken, Resume, RunnerProfile, Lock, Move, OpportunityFeedback, EmailPreference, Entitlement, Notification):
        await db.execute(delete(model).where(model.user_id == user.id))
    await db.execute(delete(TrustReport).where(TrustReport.user_id == user.id))
    await db.execute(delete(OrganisationMembership).where(OrganisationMembership.user_id == user.id))
    user.email = f"deleted-{user.id}@redacted.twual"
    user.full_name = "Deleted Runner"
    user.password_hash = None
    user.email_verified = False
    await db.commit()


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


@router.post("/line/{opportunity_id}/impression", status_code=201)
async def line_impression(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    return await record_line_event(opportunity_id, "impression", user, db)


@router.post("/line/{opportunity_id}/share", status_code=201)
async def line_share(opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    return await record_line_event(opportunity_id, "share", user, db)


def fit_reason(profile: RunnerProfile | None, item: Opportunity, score: int) -> str:
    if score == 0:
        return "Complete your profile to improve this match."
    matches = []
    if profile and profile.location and profile.location.lower() in item.location.lower():
        matches.append("your location")
    if profile and any(value.lower() in f"{item.title} {item.summary}".lower() for value in (profile.interests or [])):
        matches.append("your interests")
    if profile and any(value.lower() in f"{item.title} {item.summary}".lower() for value in (profile.skills or [])):
        matches.append("your skills")
    return f"This matches {', '.join(matches) or 'your current profile'} and is still open."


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


@router.get("/notifications", response_model=list[NotificationResponse])
async def notifications(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[NotificationResponse]:
    result = await db.scalars(select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(50))
    return [NotificationResponse.model_validate(item) for item in result.all()]


@router.post("/notifications/{notification_id}/read", response_model=NotificationResponse)
async def mark_notification_read(notification_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> NotificationResponse:
    item = await db.scalar(select(Notification).where(Notification.id == notification_id, Notification.user_id == user.id))
    if not item:
        raise HTTPException(status_code=404, detail="Notification not found")
    item.read_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(item)
    return NotificationResponse.model_validate(item)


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


@router.post("/sources/onboarding", status_code=201)
async def create_source(payload: OrganisationCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    domain = user.email.rsplit("@", 1)[-1].lower()
    if domain in FREE_EMAIL_DOMAINS:
        raise HTTPException(status_code=422, detail="Use an organisation or institutional email address")
    source = Organisation(name=payload.name, organisation_type=payload.organisation_type, website=str(payload.website) if payload.website else None)
    db.add(source)
    await db.flush()
    db.add(OrganisationMembership(organisation_id=source.id, user_id=user.id, role="owner"))
    verification = OrganisationVerification(organisation_id=source.id, requested_tier="listed")
    db.add(verification)
    user.role = "source"
    await db.commit()
    return {"id": source.id, "verification_case_id": verification.id, "status": "pending_review", "verification_tier": source.verification_tier}


@router.get("/sources/mine")
async def my_sources(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = await db.execute(
        select(OrganisationMembership, Organisation)
        .join(Organisation, Organisation.id == OrganisationMembership.organisation_id)
        .where(OrganisationMembership.user_id == user.id, OrganisationMembership.active.is_(True))
        .order_by(OrganisationMembership.created_at.asc())
    )
    return [{"id": source.id, "name": source.name, "organisation_type": source.organisation_type, "website": source.website, "role": membership.role, "verified": source.verified, "verification_tier": source.verification_tier} for membership, source in rows.all()]


@router.get("/sources/{source_id}")
async def source_detail(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    await organisation_member(source_id, user.id, db)
    source = await db.get(Organisation, source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Organisation not found")
    verification = await db.scalar(select(OrganisationVerification).where(OrganisationVerification.organisation_id == source_id).order_by(OrganisationVerification.created_at.desc()))
    return {"id": source.id, "name": source.name, "organisation_type": source.organisation_type, "website": source.website, "verified": source.verified, "verification_tier": source.verification_tier, "verification_status": verification.status if verification else "not_submitted"}


@router.get("/sources/{source_id}/opportunities", response_model=list[OpportunityResponse])
async def source_opportunities(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[OpportunityResponse]:
    await organisation_member(source_id, user.id, db)
    result = await db.scalars(select(Opportunity).where(Opportunity.organisation_id == source_id).order_by(Opportunity.created_at.desc()))
    return [opportunity_payload(item) for item in result.all()]


@router.post("/sources/{source_id}/evidence", status_code=201)
async def source_evidence(source_id: str, payload: OrganisationEvidenceCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await organisation_member(source_id, user.id, db, {"owner", "admin"})
    evidence = OrganisationEvidence(organisation_id=source_id, evidence_type=payload.evidence_type, reference=payload.reference)
    db.add(evidence)
    await db.commit()
    return {"id": evidence.id, "status": evidence.status}


@router.post("/sources/{source_id}/members/invite", status_code=201)
async def invite_source_member(source_id: str, payload: OrganisationInviteCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await organisation_member(source_id, user.id, db, {"owner", "admin"})
    token = secrets.token_urlsafe(32)
    invitation = OrganisationInvitation(organisation_id=source_id, email=payload.email.lower(), role=payload.role, token_hash=hashlib.sha256(token.encode()).hexdigest(), expires_at=datetime.now(timezone.utc) + timedelta(days=7))
    db.add(invitation)
    await db.commit()
    delivery = EmailDelivery(recipient=invitation.email, template="organisation_invitation", status="queued")
    try:
        provider_id, delivery_status = await send_resend_email(invitation.email, "You have been invited to Twual", "<p>You have been invited to join an organisation on Twual.</p>")
        delivery.provider_message_id = provider_id
        delivery.status = delivery_status
    except Exception as exc:  # noqa: BLE001 - delivery failure is recorded without breaking the invite.
        delivery.status = "failed"
        delivery.error = str(exc)
    db.add(delivery)
    await db.commit()
    return {"id": invitation.id, "status": "pending", "invite_token": token if get_settings().app_env == "development" else ""}


@router.get("/sources/{source_id}/members")
async def source_members(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    await organisation_member(source_id, user.id, db, {"owner", "admin"})
    rows = await db.execute(select(OrganisationMembership, User).join(User, User.id == OrganisationMembership.user_id).where(OrganisationMembership.organisation_id == source_id, OrganisationMembership.active.is_(True)))
    return [{"user_id": member.user_id, "email": member_user.email, "full_name": member_user.full_name, "role": member.role} for member, member_user in rows.all()]


@router.post("/sources/invitations/{invitation_id}/accept")
async def accept_source_invitation(invitation_id: str, payload: ActionTokenRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    invitation = await db.get(OrganisationInvitation, invitation_id)
    if not invitation or invitation.status != "pending" or invitation.email != user.email or invitation.token_hash != hashlib.sha256(payload.token.encode()).hexdigest() or is_expired(invitation.expires_at):
        raise HTTPException(status_code=400, detail="Invalid or expired organisation invitation")
    existing = await db.scalar(select(OrganisationMembership).where(OrganisationMembership.organisation_id == invitation.organisation_id, OrganisationMembership.user_id == user.id))
    if not existing:
        db.add(OrganisationMembership(organisation_id=invitation.organisation_id, user_id=user.id, role=invitation.role))
    invitation.status = "accepted"
    await db.commit()
    return {"status": "accepted", "organisation_id": invitation.organisation_id}


@router.post("/sources/{source_id}/opportunities", response_model=OpportunityResponse, status_code=201)
async def source_opportunity(source_id: str, payload: OpportunityCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    source = await db.get(Organisation, source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Organisation not found")
    await organisation_member(source_id, user.id, db, {"owner", "admin", "editor"})
    item = Opportunity(**payload.model_dump(), organisation_id=source.id, status=OpportunityStatus.DRAFT)
    item.application_url = str(item.application_url)
    item.source_url = str(item.source_url)
    db.add(item)
    await db.flush()
    prior_posts = int(await db.scalar(select(func.count()).select_from(OpportunitySubmission).where(OpportunitySubmission.organisation_id == source.id)) or 0)
    db.add(OpportunitySubmission(opportunity_id=item.id, organisation_id=source.id, submitted_by_user_id=user.id, first_post=prior_posts == 0))
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.patch("/sources/{source_id}/opportunities/{opportunity_id}", response_model=OpportunityResponse)
async def update_source_opportunity(source_id: str, opportunity_id: str, payload: SourceOpportunityUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    await organisation_member(source_id, user.id, db, {"owner", "admin", "editor"})
    item = await db.scalar(select(Opportunity).where(Opportunity.id == opportunity_id, Opportunity.organisation_id == source_id))
    if not item or item.status not in {OpportunityStatus.DRAFT, OpportunityStatus.REJECTED}:
        raise HTTPException(status_code=404, detail="Editable opportunity not found")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(item, field, str(value) if field in {"application_url", "source_url"} and value else value)
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/sources/{source_id}/opportunities/{opportunity_id}/pause")
async def pause_source_opportunity(source_id: str, opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await organisation_member(source_id, user.id, db, {"owner", "admin"})
    item = await db.scalar(select(Opportunity).where(Opportunity.id == opportunity_id, Opportunity.organisation_id == source_id))
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    item.status = OpportunityStatus.PAUSED
    await db.commit()
    return {"status": "paused", "opportunity_id": opportunity_id}


@router.post("/sources/{source_id}/opportunities/{opportunity_id}/submit", response_model=OpportunityResponse)
async def submit_source_opportunity(source_id: str, opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    await organisation_member(source_id, user.id, db, {"owner", "admin", "editor"})
    source = await db.get(Organisation, source_id)
    item = await db.scalar(select(Opportunity).where(Opportunity.id == opportunity_id, Opportunity.organisation_id == source_id))
    submission = await db.scalar(select(OpportunitySubmission).where(OpportunitySubmission.opportunity_id == opportunity_id))
    if not source or not item or not submission:
        raise HTTPException(status_code=404, detail="Opportunity submission not found")
    if not source.verified:
        raise HTTPException(status_code=403, detail="Organisation verification is required before submission")
    clean_posts = int(await db.scalar(select(func.count()).select_from(OpportunitySubmission).join(Opportunity, Opportunity.id == OpportunitySubmission.opportunity_id).where(OpportunitySubmission.organisation_id == source_id, Opportunity.status == OpportunityStatus.PUBLISHED)) or 0)
    if clean_posts >= 3:
        item.status = OpportunityStatus.PUBLISHED
        item.verification_label = "Verified Organisation"
    else:
        item.status = OpportunityStatus.PENDING_REVIEW
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/opportunities/{opportunity_id}/events", status_code=201)
async def opportunity_event(opportunity_id: str, payload: OpportunityEventCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    item = await db.get(Opportunity, opportunity_id)
    if not item or item.status != OpportunityStatus.PUBLISHED:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    submission = await db.scalar(select(OpportunitySubmission).where(OpportunitySubmission.opportunity_id == opportunity_id))
    db.add(OpportunityEvent(opportunity_id=opportunity_id, organisation_id=submission.organisation_id if submission else item.organisation_id, user_id=user.id, event_type=payload.event_type, metadata_json=payload.metadata))
    await db.commit()
    return {"status": "recorded"}


@router.get("/sources/{source_id}/analytics")
async def source_analytics(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    await organisation_member(source_id, user.id, db, {"owner", "admin", "analyst"})
    rows = await db.execute(select(OpportunityEvent.event_type, OpportunityEvent.opportunity_id).where(OpportunityEvent.organisation_id == source_id))
    totals: dict[str, int] = {}
    by_opportunity: dict[str, dict[str, int]] = {}
    for event_type, opportunity_id in rows.all():
        totals[event_type] = totals.get(event_type, 0) + 1
        by_opportunity.setdefault(opportunity_id, {})[event_type] = by_opportunity.setdefault(opportunity_id, {}).get(event_type, 0) + 1
    return {"organisation_id": source_id, "totals": totals, "by_opportunity": by_opportunity}


@router.post("/admin/sources/{source_id}/verify")
async def verify_source(source_id: str, payload: dict[str, str], user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    source = await db.get(Organisation, source_id)
    case = await db.scalar(select(OrganisationVerification).where(OrganisationVerification.organisation_id == source_id, OrganisationVerification.status == "pending").order_by(OrganisationVerification.created_at.desc()))
    if not source or not case:
        raise HTTPException(status_code=404, detail="Pending verification case not found")
    decision = payload.get("decision", "approve")
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=422, detail="Decision must be approve or reject")
    case.status = "approved" if decision == "approve" else "rejected"
    case.reviewer_id = user.id
    case.decision_notes = payload.get("notes")
    case.reviewed_at = datetime.now(timezone.utc)
    if decision == "approve":
        source.verified = True
        source.verification_tier = payload.get("tier", case.requested_tier)
    db.add(AuditLog(actor_id=user.id, action=f"source_verification.{case.status}", entity_type="organisation", entity_id=source.id, metadata_json={"tier": source.verification_tier}))
    await db.commit()
    return {"organisation_id": source.id, "status": case.status, "verification_tier": source.verification_tier}


@router.get("/admin/source-verifications")
async def source_verifications(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = await db.execute(select(OrganisationVerification, Organisation).join(Organisation, Organisation.id == OrganisationVerification.organisation_id).where(OrganisationVerification.status == "pending").order_by(OrganisationVerification.created_at.asc()))
    return [{"id": case.id, "organisation_id": source.id, "organisation_name": source.name, "requested_tier": case.requested_tier, "status": case.status} for case, source in rows.all()]


@router.post("/sources/{source_id}/opportunities/{opportunity_id}/media", status_code=201)
async def add_opportunity_media(source_id: str, opportunity_id: str, file: UploadFile = File(...), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await organisation_member(source_id, user.id, db, {"owner", "admin", "editor"})
    item = await db.scalar(select(Opportunity).where(Opportunity.id == opportunity_id, Opportunity.organisation_id == source_id))
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    if not (file.content_type or "").startswith(("image/", "video/")):
        raise HTTPException(status_code=415, detail="Only image and video media are supported")
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Media must be 10MB or smaller")
    try:
        await scan_upload(content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The uploaded media failed malware scanning") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Media scanning is temporarily unavailable") from exc
    storage_key = f"opportunities/{opportunity_id}/{secrets.token_urlsafe(12)}-{Path(file.filename or 'media').name}"
    await store_private_object(storage_key, content, file.content_type)
    media = OpportunityMedia(opportunity_id=opportunity_id, media_type=file.content_type, storage_key=storage_key)
    db.add(media)
    await db.commit()
    return {"id": media.id, "storage_key": storage_key, "status": "stored"}


@router.get("/me/email-preferences")
async def email_preferences(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    preferences = await db.scalar(select(EmailPreference).where(EmailPreference.user_id == user.id))
    if not preferences:
        preferences = EmailPreference(user_id=user.id)
        db.add(preferences)
        await db.commit()
    return {"transactional": preferences.transactional, "opportunity_digest": preferences.opportunity_digest, "deadline_reminders": preferences.deadline_reminders, "source_updates": preferences.source_updates}


@router.patch("/me/email-preferences")
async def update_email_preferences(payload: EmailPreferenceUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    preferences = await db.scalar(select(EmailPreference).where(EmailPreference.user_id == user.id))
    if not preferences:
        preferences = EmailPreference(user_id=user.id)
        db.add(preferences)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(preferences, field, value)
    await db.commit()
    return {"status": "updated"}


@router.patch("/me/preferences")
async def update_preferences(payload: EmailPreferenceUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await update_email_preferences(payload, user, db)


@router.get("/billing/plans", response_model=list[BillingPlanResponse])
async def billing_plans(db: AsyncSession = Depends(get_db)) -> list[BillingPlanResponse]:
    settings = get_settings()
    rows = list((await db.scalars(select(BillingPlan).where(BillingPlan.active.is_(True)).order_by(BillingPlan.price_minor.asc()))).all())
    if not rows:
        rows = [BillingPlan(id="plan_free", code="twual_free", display_name="Twual Free", price_minor=0, currency="NGN", interval="monthly", features=["Personalised Line", "Free opportunity discovery", "Locker"], active=True), BillingPlan(id="plan_plus", code="twual_plus", display_name="Twual Plus", price_minor=settings.paystack_plus_amount, currency=settings.paystack_currency, interval="monthly", paystack_plan_code=settings.paystack_plus_plan_code, features=["Everything in Free", "Additional Locker capacity", "Deadline reminders", "Advanced alerts", "Application planning tools"], active=True)]
    return [BillingPlanResponse(code=row.code, display_name=row.display_name, price_minor=row.price_minor, currency=row.currency, interval=row.interval, features=row.features or [], active=row.active, paystack_configured=bool(row.code != "twual_plus" or settings.paystack_secret_key and (row.paystack_plan_code or settings.paystack_plus_plan_code))) for row in rows]


@router.post("/billing/checkout", response_model=BillingCheckoutResponse)
async def billing_checkout(payload: BillingCheckoutRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutResponse:
    settings = get_settings()
    plan = await db.scalar(select(BillingPlan).where(BillingPlan.code == payload.plan_code, BillingPlan.active.is_(True)))
    if not plan:
        plan = BillingPlan(id="plan_plus", code="twual_plus", display_name="Twual Plus", price_minor=settings.paystack_plus_amount, currency=settings.paystack_currency, interval="monthly", paystack_plan_code=settings.paystack_plus_plan_code, features=[])
    active = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code == payload.plan_code, Subscription.status.in_(["active", "non_renewing"])).order_by(Subscription.created_at.desc()))
    if active and (not active.current_period_end or not is_expired(active.current_period_end)):
        raise HTTPException(status_code=409, detail="Twual Plus is already active for this account")
    pending = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user.id, BillingCheckoutSession.plan_code == payload.plan_code, BillingCheckoutSession.status == "pending").order_by(BillingCheckoutSession.created_at.desc()))
    if pending and pending.authorization_url and (not pending.expires_at or not is_expired(pending.expires_at)):
        return BillingCheckoutResponse(reference=pending.reference, authorization_url=pending.authorization_url, checkout_session_id=pending.id, status=pending.status)

    reference = f"twual_{secrets.token_urlsafe(18)}"
    session = BillingCheckoutSession(user_id=user.id, plan_code=plan.code, reference=reference, amount=plan.price_minor or settings.paystack_plus_amount, currency=plan.currency, status="pending", expires_at=datetime.now(timezone.utc) + timedelta(hours=2))
    db.add(session)
    await db.flush()
    try:
        checkout = await PaystackProvider().initialize_transaction(email=user.email, amount=session.amount, currency=session.currency, plan_code=plan.paystack_plan_code or settings.paystack_plus_plan_code, metadata={"user_id": user.id, "product": "twual_plus", "checkout_session_id": session.id}, callback_url=settings.paystack_callback_url or f"{settings.frontend_url.rstrip('/')}/app/billing/result", reference=reference)
    except Exception as exc:
        session.status = "failed"
        session.provider_response = {"error": str(exc)}
        await db.commit()
        raise HTTPException(status_code=503, detail="Paystack checkout is temporarily unavailable") from exc
    session.authorization_url = checkout.get("authorization_url")
    session.provider_response = checkout
    subscription = Subscription(user_id=user.id, plan_code=plan.code, status="pending")
    db.add(subscription)
    await db.commit()
    if not session.authorization_url:
        raise HTTPException(status_code=503, detail="Paystack did not return a checkout URL")
    return BillingCheckoutResponse(reference=reference, authorization_url=session.authorization_url, checkout_session_id=session.id, status=session.status)


@router.get("/billing/summary", response_model=BillingSummaryResponse)
async def billing_summary(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingSummaryResponse:
    settings = get_settings()
    plan = await db.scalar(select(BillingPlan).where(BillingPlan.code == "twual_plus"))
    plus = BillingPlanResponse(code="twual_plus", display_name="Twual Plus", price_minor=plan.price_minor if plan else settings.paystack_plus_amount, currency=plan.currency if plan else settings.paystack_currency, interval=plan.interval if plan else "monthly", features=(plan.features if plan else ["Additional Locker capacity", "Deadline reminders", "Advanced alerts", "Application planning tools"]), active=True, paystack_configured=bool(settings.paystack_secret_key and (settings.paystack_plus_plan_code or (plan and plan.paystack_plan_code))))
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code == "twual_plus").order_by(Subscription.created_at.desc()))
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.code == "twual_plus", Entitlement.status == "active"))
    payment = await db.scalar(select(BillingPayment).where(BillingPayment.user_id == user.id).order_by(BillingPayment.created_at.desc()))
    pending = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.user_id == user.id, BillingCheckoutSession.status == "pending"))
    return BillingSummaryResponse(current_plan=plus if entitlement else BillingPlanResponse(code="twual_free", display_name="Twual Free", price_minor=0, currency="NGN", interval="monthly", features=["Personalised Line", "Free opportunity discovery", "Locker"], active=True), subscription=SubscriptionResponse.model_validate(subscription) if subscription else None, entitlement_active=bool(entitlement), pending_checkout=bool(pending), latest_payment_status=payment.status if payment else None, next_billing_date=subscription.current_period_end if subscription else None)


@router.get("/billing/checkout/{reference}", response_model=BillingCheckoutStatusResponse)
async def billing_checkout_status(reference: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutStatusResponse:
    session = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference, BillingCheckoutSession.user_id == user.id))
    if not session:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    payment = await db.scalar(select(BillingPayment).where(BillingPayment.reference == reference, BillingPayment.user_id == user.id))
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.plan_code == session.plan_code).order_by(Subscription.created_at.desc()))
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.code == "twual_plus", Entitlement.status == "active"))
    status = "success" if entitlement and payment and payment.status == "success" else (payment.status if payment else session.status)
    if session.expires_at and is_expired(session.expires_at) and status == "pending":
        status = "expired"
    return BillingCheckoutStatusResponse(reference=reference, status=status, plan_code=session.plan_code, authorization_url=session.authorization_url, payment_status=payment.status if payment else None, subscription_status=subscription.status if subscription else None, entitlement_active=bool(entitlement), message="Payment is being confirmed by Paystack." if status == "pending" else None)


@router.post("/billing/checkout/{reference}/verify", response_model=BillingCheckoutStatusResponse)
async def verify_billing_checkout(reference: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> BillingCheckoutStatusResponse:
    session = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference, BillingCheckoutSession.user_id == user.id))
    if not session:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    try:
        result = await PaystackProvider().verify_transaction(reference)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack verification is temporarily unavailable") from exc
    event_id = f"verification:{reference}:{result.get('id') or result.get('status', 'unknown')}"
    event = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == event_id))
    if not event:
        event = PaymentEvent(provider_event_id=event_id, event_type="charge.success" if str(result.get("status", "")).lower() == "success" else "charge.failed", payload={"event": "charge.success", "data": result}, processed=True)
        db.add(event)
        await apply_provider_event(db, event.event_type, event.payload)
        await db.commit()
    return await billing_checkout_status(reference, user, db)


@router.get("/billing/subscription", response_model=list[SubscriptionResponse])
async def subscriptions(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[SubscriptionResponse]:
    result = await db.scalars(select(Subscription).where(Subscription.user_id == user.id).order_by(Subscription.created_at.desc()))
    return [SubscriptionResponse.model_validate(item) for item in result.all()]


@router.get("/billing/payments", response_model=list[BillingPaymentResponse])
async def billing_payments(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[BillingPaymentResponse]:
    result = await db.scalars(select(BillingPayment).where(BillingPayment.user_id == user.id).order_by(BillingPayment.created_at.desc()).limit(100))
    return [BillingPaymentResponse.model_validate(item) for item in result.all()]


@router.post("/billing/subscription/cancel")
async def cancel_billing_subscription(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | bool]:
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.status == "active").order_by(Subscription.created_at.desc()))
    if not subscription or not subscription.provider_subscription_ref:
        raise HTTPException(status_code=404, detail="An active Paystack subscription was not found")
    try:
        await PaystackProvider().cancel_subscription(subscription.provider_subscription_ref, subscription.provider_subscription_token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack could not schedule cancellation") from exc
    subscription.status = "non_renewing"
    subscription.cancel_at_period_end = True
    subscription.cancelled_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": subscription.status, "cancel_at_period_end": True}


@router.post("/billing/subscription/resume")
async def resume_billing_subscription(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | bool]:
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id, Subscription.status == "non_renewing").order_by(Subscription.created_at.desc()))
    if not subscription or not subscription.provider_subscription_ref:
        raise HTTPException(status_code=404, detail="A non-renewing Paystack subscription was not found")
    try:
        await PaystackProvider().enable_subscription(subscription.provider_subscription_ref, subscription.provider_subscription_token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack could not resume this subscription") from exc
    subscription.status = "active"
    subscription.cancel_at_period_end = False
    subscription.cancelled_at = None
    await db.commit()
    return {"status": subscription.status, "cancel_at_period_end": False}


@router.get("/billing/entitlements")
async def entitlements(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.scalars(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.status == "active"))
    return [{"code": item.code, "source": item.source, "expires_at": item.expires_at} for item in result.all()]


@router.post("/admin/twual-open/seats", status_code=201)
async def create_twual_open_seats(payload: TwualOpenSeatCreate, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | int]:
    seats = TwualOpenSeat(sponsor=payload.sponsor, total_seats=payload.total_seats)
    db.add(seats)
    await db.commit()
    return {"id": seats.id, "sponsor": seats.sponsor, "total_seats": seats.total_seats, "allocated_seats": seats.allocated_seats}


@router.post("/admin/twual-open/seats/{seat_id}/allocate")
async def allocate_twual_open_seat(seat_id: str, payload: TwualOpenAllocateRequest, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | int]:
    seats = await db.get(TwualOpenSeat, seat_id)
    user = await db.get(User, payload.user_id)
    if not seats or seats.status != "active":
        raise HTTPException(status_code=404, detail="Active seat pool not found")
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if seats.allocated_seats >= seats.total_seats:
        raise HTTPException(status_code=409, detail="No sponsored seats remain")
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.code == "twual_open", Entitlement.status == "active"))
    if not entitlement:
        db.add(Entitlement(user_id=user.id, code="twual_open", source=seats.sponsor, status="active"))
        seats.allocated_seats += 1
    await db.commit()
    return {"status": "allocated", "seat_pool_id": seats.id, "allocated_seats": seats.allocated_seats}


@router.get("/admin/twual-open/seats")
async def list_twual_open_seats(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.scalars(select(TwualOpenSeat).order_by(TwualOpenSeat.created_at.desc()))
    return [{"id": item.id, "sponsor": item.sponsor, "total_seats": item.total_seats, "allocated_seats": item.allocated_seats, "status": item.status} for item in result.all()]


@router.get("/admin/reviews")
async def reviews(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[OpportunityResponse]:
    result = await db.scalars(select(Opportunity).where(Opportunity.status == OpportunityStatus.PENDING_REVIEW).order_by(Opportunity.created_at.asc()))
    return [opportunity_payload(item) for item in result.all()]


@router.post("/admin/ingestion/sources", status_code=201)
async def create_ingestion_source(payload: IngestionSourceCreate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    source = IngestionSource(name=payload.name, source_url=str(payload.source_url), source_type=payload.source_type)
    db.add(source)
    await db.flush()
    db.add(AuditLog(actor_id=user.id, action="ingestion_source.created", entity_type="ingestion_source", entity_id=source.id))
    await db.commit()
    return {"id": source.id, "status": "active"}


@router.post("/admin/ingestion/sources/{source_id}/run", response_model=IngestionCandidateResponse, status_code=201)
async def run_ingestion(source_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> IngestionCandidateResponse:
    source = await db.get(IngestionSource, source_id)
    if not source or not source.active:
        raise HTTPException(status_code=404, detail="Ingestion source not found")
    try:
        body, content_type = await fetch_source(source.source_url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Source fetch failed: {exc}") from exc
    digest = content_hash(body)
    duplicate = await db.scalar(select(IngestionCandidate).where(IngestionCandidate.content_hash == digest))
    if duplicate:
        raise HTTPException(status_code=409, detail="This source content has already been ingested")
    extracted = extract_opportunity(source.source_url, body, content_type)
    snapshot_ref = await persist_raw_snapshot(source.source_url, body, content_type)
    candidate = IngestionCandidate(
        source_id=source.id,
        source_url=source.source_url,
        content_hash=digest,
        title=extracted.title,
        summary=extracted.summary,
        category=extracted.category,
        location=extracted.location,
        application_url=extracted.application_url,
        deadline=extracted.deadline,
        benefits=extracted.benefits,
        eligibility=extracted.eligibility,
        extraction=extracted.extraction,
        confidence=extracted.confidence,
        raw_snapshot_ref=snapshot_ref,
    )
    db.add(candidate)
    await db.flush()
    source.last_fetched_at = datetime.now(timezone.utc)
    db.add(AuditLog(actor_id=user.id, action="ingestion_candidate.created", entity_type="ingestion_candidate", entity_id=candidate.id, metadata_json={"source_id": source.id, "content_hash": digest}))
    await db.commit()
    await db.refresh(candidate)
    return IngestionCandidateResponse.model_validate(candidate)


@router.get("/admin/ingestion/candidates", response_model=list[IngestionCandidateResponse])
async def ingestion_candidates(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[IngestionCandidateResponse]:
    result = await db.scalars(select(IngestionCandidate).where(IngestionCandidate.status == "pending_review").order_by(IngestionCandidate.fetched_at.asc()))
    return [IngestionCandidateResponse.model_validate(item) for item in result.all()]


@router.get("/admin/sheet-sync/config", response_model=SheetSyncConfigResponse)
async def sheet_sync_config(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> SheetSyncConfigResponse:
    settings = get_settings()
    latest = await db.scalar(select(SheetSyncRun).order_by(SheetSyncRun.started_at.desc()))
    return SheetSyncConfigResponse(
        enabled=settings.google_sheets_sync_enabled,
        spreadsheet_id=settings.google_sheets_spreadsheet_id,
        source_url=settings.google_sheets_source_url,
        sheet_name=settings.google_sheets_opportunities_tab,
        last_synced_at=latest.completed_at if latest and latest.status == "completed" else None,
    )


@router.get("/admin/sheet-sync/runs", response_model=list[SheetSyncRunResponse])
async def sheet_sync_runs(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[SheetSyncRunResponse]:
    result = await db.scalars(select(SheetSyncRun).order_by(SheetSyncRun.started_at.desc()).limit(20))
    return [sheet_sync_run_payload(run) for run in result.all()]


@router.get("/admin/sheet-sync/runs/{run_id}", response_model=SheetSyncRunDetailResponse)
async def sheet_sync_run_detail(run_id: str, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> SheetSyncRunDetailResponse:
    run = await db.get(SheetSyncRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Sheet sync run not found")
    rows = await db.scalars(select(SheetSyncRow).where(SheetSyncRow.run_id == run_id).order_by(SheetSyncRow.row_number.asc()))
    return SheetSyncRunDetailResponse(**sheet_sync_run_payload(run).model_dump(), rows=[sheet_sync_row_payload(row) for row in rows.all()])


@router.post("/admin/sheet-sync/sync", response_model=SheetSyncRunDetailResponse, status_code=201)
async def sync_public_opportunity_sheet(user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> SheetSyncRunDetailResponse:
    settings = get_settings()
    if not settings.google_sheets_sync_enabled:
        raise HTTPException(status_code=409, detail="Google Sheet synchronisation is disabled")
    run = SheetSyncRun(
        spreadsheet_id=settings.google_sheets_spreadsheet_id,
        source_url=settings.google_sheets_source_url,
        sheet_name=settings.google_sheets_opportunities_tab,
        created_by=user.id,
    )
    db.add(run)
    await db.flush()
    try:
        content = await fetch_public_csv(settings)
        parsed_rows = parse_csv(content)
    except Exception as exc:
        run.status = "failed"
        run.error_message = str(exc)[:1000]
        run.completed_at = datetime.now(timezone.utc)
        await db.commit()
        raise HTTPException(status_code=502, detail=f"Could not synchronise the public opportunity sheet: {exc}") from exc

    # The raw row snapshot is retained in the run record. When MongoDB is
    # configured, the same CSV can also be archived by the ingestion layer.
    raw_snapshot_ref = f"sheet://{run.id}/{settings.google_sheets_opportunities_tab}"
    if settings.mongodb_url:
        try:
            raw_snapshot_ref = await persist_raw_snapshot(public_csv_url(settings), content, "text/csv")
        except Exception as exc:  # noqa: BLE001 - keep admin preview usable while surfacing the warning
            run.error_message = f"Mongo raw snapshot unavailable: {exc}"[:1000]

    source = await db.scalar(select(IngestionSource).where(IngestionSource.source_url == settings.google_sheets_source_url))
    if not source:
        source = IngestionSource(name="Twual Opportunity Feed", source_url=settings.google_sheets_source_url, source_type="google_sheet")
        db.add(source)
        await db.flush()
    source.last_fetched_at = datetime.now(timezone.utc)

    seen_keys: set[str] = set()
    created_candidate_count = 0
    duplicate_count = 0
    for parsed in parsed_rows:
        row_status = "pending_review"
        row_warnings = list(parsed.warnings)
        candidate_id: str | None = None
        if parsed.errors:
            row_status = "rejected"
        elif parsed.dedupe_key in seen_keys:
            row_status = "duplicate"
            row_warnings.append("Duplicate key appears more than once in this sheet sync")
            duplicate_count += 1
        else:
            previous = await db.scalar(
                select(SheetSyncRow)
                .join(SheetSyncRun, SheetSyncRun.id == SheetSyncRow.run_id)
                .where(
                    SheetSyncRun.spreadsheet_id == settings.google_sheets_spreadsheet_id,
                    SheetSyncRow.dedupe_key == parsed.dedupe_key,
                )
                .order_by(SheetSyncRow.created_at.desc())
            )
            if previous and previous.content_hash == parsed.content_hash and previous.status in {"pending_review", "published", "rejected", "duplicate"}:
                row_status = "duplicate"
                row_warnings.append("Already imported with the same content hash")
                duplicate_count += 1
            else:
                fields = candidate_fields(parsed, raw_snapshot_ref)
                candidate = IngestionCandidate(
                    source_id=source.id,
                    source_url=fields["source_url"],
                    content_hash=parsed.content_hash,
                    title=fields["title"],
                    summary=fields["summary"],
                    category=fields["category"],
                    location=fields["location"],
                    application_url=fields["application_url"],
                    deadline=fields["deadline"],
                    benefits=fields["benefits"],
                    eligibility=fields["eligibility"],
                    extraction=fields["extraction"],
                    confidence=fields["confidence"],
                    raw_snapshot_ref=raw_snapshot_ref,
                )
                db.add(candidate)
                await db.flush()
                candidate_id = candidate.id
                created_candidate_count += 1
            seen_keys.add(parsed.dedupe_key)
        db.add(SheetSyncRow(
            run_id=run.id,
            row_number=parsed.row_number,
            sheet_record_id=parsed.normalized.get("record_id"),
            dedupe_key=parsed.dedupe_key,
            content_hash=parsed.content_hash,
            title=parsed.normalized.get("title", ""),
            provider=parsed.normalized.get("provider", ""),
            status=row_status,
            candidate_id=candidate_id,
            image_url=parsed.normalized.get("image_url"),
            raw_data=parsed.raw,
            normalized_data=parsed.normalized,
            validation_errors=parsed.errors,
            warnings=row_warnings,
        ))

    run.total_rows = len(parsed_rows)
    run.candidate_rows = created_candidate_count
    run.rejected_rows = sum(1 for row in parsed_rows if row.errors)
    run.warning_rows = sum(1 for row in parsed_rows if row.warnings)
    run.duplicate_rows = duplicate_count
    run.status = "completed"
    run.completed_at = datetime.now(timezone.utc)
    db.add(AuditLog(actor_id=user.id, action="sheet_sync.completed", entity_type="sheet_sync_run", entity_id=run.id, metadata_json={"rows": run.total_rows, "candidates": run.candidate_rows, "rejected": run.rejected_rows, "duplicates": run.duplicate_rows}))
    await db.commit()
    rows = await db.scalars(select(SheetSyncRow).where(SheetSyncRow.run_id == run.id).order_by(SheetSyncRow.row_number.asc()))
    return SheetSyncRunDetailResponse(**sheet_sync_run_payload(run).model_dump(), rows=[sheet_sync_row_payload(row) for row in rows.all()])


@router.post("/admin/sheet-sync/rows/{row_id}/publish", response_model=OpportunityResponse)
async def publish_sheet_sync_row(row_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    row = await db.get(SheetSyncRow, row_id)
    if not row or not row.candidate_id:
        raise HTTPException(status_code=404, detail="Publishable sheet row not found")
    if row.status != "pending_review":
        raise HTTPException(status_code=409, detail=f"This row is already {row.status}")
    candidate = await db.get(IngestionCandidate, row.candidate_id)
    if not candidate or candidate.status != "pending_review":
        raise HTTPException(status_code=409, detail="This row no longer has a pending candidate")
    item = await publish_ingestion_candidate(candidate, user, db)
    row.status = "published"
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/admin/sheet-sync/rows/{row_id}/reject")
async def reject_sheet_sync_row(row_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    row = await db.get(SheetSyncRow, row_id)
    if not row:
        raise HTTPException(status_code=404, detail="Sheet row not found")
    if row.candidate_id:
        candidate = await db.get(IngestionCandidate, row.candidate_id)
        if candidate:
            candidate.status = "rejected"
    row.status = "rejected"
    db.add(AuditLog(actor_id=user.id, action="sheet_sync.row_rejected", entity_type="sheet_sync_row", entity_id=row.id))
    await db.commit()
    return {"status": "rejected", "row_id": row.id}


@router.post("/admin/sheet-sync/runs/{run_id}/publish-all")
async def publish_all_sheet_sync_rows(run_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, int | str]:
    run = await db.get(SheetSyncRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Sheet sync run not found")
    rows = list((await db.scalars(select(SheetSyncRow).where(SheetSyncRow.run_id == run_id, SheetSyncRow.status == "pending_review"))).all())
    published = 0
    rejected = 0
    duplicates = 0
    for row in rows:
        candidate = await db.get(IngestionCandidate, row.candidate_id) if row.candidate_id else None
        if not candidate or candidate.status != "pending_review":
            row.status = "rejected"
            rejected += 1
            continue
        try:
            await publish_ingestion_candidate(candidate, user, db)
            row.status = "published"
            published += 1
        except HTTPException as exc:
            if exc.status_code == 409:
                row.status = "duplicate"
                duplicates += 1
            else:
                row.status = "rejected"
                row.validation_errors = [*(row.validation_errors or []), str(exc.detail)]
                rejected += 1
    db.add(AuditLog(actor_id=user.id, action="sheet_sync.publish_all", entity_type="sheet_sync_run", entity_id=run.id, metadata_json={"published": published, "rejected": rejected, "duplicates": duplicates}))
    await db.commit()
    return {"status": "completed", "published": published, "rejected": rejected, "duplicates": duplicates}


@router.post("/admin/ingestion/candidates/{candidate_id}/approve", response_model=OpportunityResponse)
async def approve_candidate(candidate_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    candidate = await db.get(IngestionCandidate, candidate_id)
    if not candidate or candidate.status != "pending_review":
        raise HTTPException(status_code=404, detail="Pending ingestion candidate not found")
    item = await publish_ingestion_candidate(candidate, user, db)
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/admin/ingestion/candidates/{candidate_id}/reject")
async def reject_candidate(candidate_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    candidate = await db.get(IngestionCandidate, candidate_id)
    if not candidate:
        raise HTTPException(status_code=404, detail="Ingestion candidate not found")
    candidate.status = "rejected"
    db.add(AuditLog(actor_id=user.id, action="ingestion_candidate.rejected", entity_type="ingestion_candidate", entity_id=candidate.id))
    await db.commit()
    return {"status": "rejected", "candidate_id": candidate.id}


@router.post("/admin/opportunities/{opportunity_id}/approve", response_model=OpportunityResponse)
async def approve(opportunity_id: str, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    item = await db.get(Opportunity, opportunity_id)
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    if item.deadline and is_expired(item.deadline):
        raise HTTPException(status_code=422, detail="Expired opportunities cannot be published")
    if item.organisation_id:
        source = await db.get(Organisation, item.organisation_id)
        if not source or not source.verified:
            raise HTTPException(status_code=403, detail="Organisation verification is required before publication")
    item.status = OpportunityStatus.PUBLISHED
    item.verification_label = "Reviewed Source"
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.get("/admin/reports", response_model=list[TrustReportResponse])
async def trust_reports(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[TrustReportResponse]:
    result = await db.scalars(select(TrustReport).where(TrustReport.status == "open").order_by(TrustReport.created_at.asc()))
    return [TrustReportResponse.model_validate(item) for item in result.all()]


@router.post("/admin/reports/{report_id}/resolve", response_model=TrustReportResponse)
async def resolve_report(report_id: str, payload: dict[str, str], user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> TrustReportResponse:
    report = await db.get(TrustReport, report_id)
    if not report:
        raise HTTPException(status_code=404, detail="Trust report not found")
    resolution = payload.get("resolution", "reviewed")
    report.status = "resolved"
    report.resolution = resolution
    report.resolved_at = datetime.now(timezone.utc)
    if resolution in {"remove", "pause"}:
        opportunity = await db.get(Opportunity, report.opportunity_id)
        if opportunity:
            opportunity.status = OpportunityStatus.REJECTED if resolution == "remove" else OpportunityStatus.PAUSED
    db.add(AuditLog(actor_id=user.id, action="trust_report.resolved", entity_type="trust_report", entity_id=report.id, metadata_json={"resolution": resolution}))
    await db.commit()
    await db.refresh(report)
    return TrustReportResponse.model_validate(report)


@router.post("/admin/opportunities/expire")
async def expire_opportunities(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, int]:
    result = await db.scalars(select(Opportunity).where(Opportunity.status == OpportunityStatus.PUBLISHED))
    expired = 0
    for item in result.all():
        if item.deadline and is_expired(item.deadline):
            item.status = OpportunityStatus.EXPIRED
            expired += 1
    await db.commit()
    return {"expired": expired}


@router.get("/admin/audit")
async def audit_logs(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(100))
    return [
        {"id": item.id, "actor_id": item.actor_id, "action": item.action, "entity_type": item.entity_type, "entity_id": item.entity_id, "metadata": item.metadata_json, "created_at": item.created_at}
        for item in result.all()
    ]


@router.get("/admin/operations")
async def operations_status(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    service_health = await health()
    settings = get_settings()
    received = await db.scalar(select(PaymentEvent).order_by(PaymentEvent.created_at.desc()))
    processed = await db.scalar(select(PaymentEvent).where(PaymentEvent.processed.is_(True)).order_by(PaymentEvent.created_at.desc()))
    pending_payments = await db.scalar(select(func.count(BillingCheckoutSession.id)).where(BillingCheckoutSession.status == "pending")) or 0
    failed_payments = await db.scalar(select(func.count(BillingPayment.id)).where(BillingPayment.status == "failed")) or 0
    duplicate_events = await db.scalar(select(func.count(PaymentEvent.id)).where(PaymentEvent.provider_event_id.like("duplicate:%"))) or 0
    failed_webhooks = await db.scalar(select(func.count(PaymentEvent.id)).where(PaymentEvent.processed.is_(False))) or 0
    state_rows = await db.execute(select(Subscription.status, func.count(Subscription.id)).group_by(Subscription.status))
    return {
        "services": service_health,
        "backup": await backup_manifest_status(),
        "configuration": {
            "storage": uses_remote_storage(),
            "malware_scanning": bool(settings.clamav_host),
            "error_tracking": bool(settings.error_tracking_dsn),
            "metrics": settings.metrics_enabled,
            "rate_limiting": settings.rate_limit_enabled,
            "retention": {"email_delivery_days": settings.retention_email_delivery_days, "snapshot_days": settings.retention_snapshot_days},
        },
        "billing": {
            "configured": bool(settings.paystack_secret_key),
            "environment": "live" if settings.paystack_secret_key.startswith("sk_live") else "test" if settings.paystack_secret_key else "not_configured",
            "plan_code_configured": bool(settings.paystack_plus_plan_code),
            "webhook_url_configured": bool(settings.paystack_webhook_url),
            "last_received_webhook": received.created_at if received else None,
            "last_processed_webhook": processed.created_at if processed else None,
            "failed_webhook_count": failed_webhooks,
            "duplicate_event_count": duplicate_events,
            "pending_payment_count": pending_payments,
            "failed_payment_count": failed_payments,
            "subscription_states": {status: count for status, count in state_rows.all()},
        },
    }


@router.get("/admin/billing/health", response_model=BillingAdminHealthResponse)
async def billing_admin_health(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> BillingAdminHealthResponse:
    payload = (await operations_status(_, db)).get("billing", {})
    return BillingAdminHealthResponse(**payload)


@router.get("/admin/billing/events")
async def billing_admin_events(reference: str | None = Query(default=None), _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    query = select(PaymentEvent).order_by(PaymentEvent.created_at.desc()).limit(100)
    if reference:
        query = query.where(PaymentEvent.payload["data"]["reference"].as_string() == reference)
    events = await db.scalars(query)
    return [{"id": event.id, "provider_event_id": event.provider_event_id, "event_type": event.event_type, "processed": event.processed, "created_at": event.created_at} for event in events.all()]


@router.post("/admin/billing/reconcile/{reference}")
async def billing_admin_reconcile(reference: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | bool | None]:
    checkout = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference))
    if not checkout:
        raise HTTPException(status_code=404, detail="Checkout reference not found")
    try:
        result = await PaystackProvider().verify_transaction(reference)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paystack verification is temporarily unavailable") from exc
    provider_id = f"admin-verification:{reference}:{result.get('id') or result.get('status', 'unknown')}"
    event = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == provider_id))
    if not event:
        event_name = "charge.success" if str(result.get("status", "")).lower() == "success" else "charge.failed"
        event = PaymentEvent(provider_event_id=provider_id, event_type=event_name, payload={"event": event_name, "data": result}, processed=True)
        db.add(event)
        await apply_provider_event(db, event_name, event.payload)
    db.add(AuditLog(actor_id=user.id, action="billing.reconcile", entity_type="billing_checkout_session", entity_id=checkout.id, metadata_json={"reference": reference, "provider_status": result.get("status")}))
    await db.commit()
    return {"reference": reference, "provider_status": str(result.get("status", "unknown")), "processed": True}


@router.get("/admin/analytics/overview")
async def analytics_overview(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    status_rows = await db.execute(select(Opportunity.status, func.count(Opportunity.id)).group_by(Opportunity.status))
    event_rows = await db.execute(select(OpportunityEvent.event_type, func.count(OpportunityEvent.id)).group_by(OpportunityEvent.event_type))
    counts = {
        "users": await db.scalar(select(func.count(User.id))) or 0,
        "organisations": await db.scalar(select(func.count(Organisation.id))) or 0,
        "open_reports": await db.scalar(select(func.count(TrustReport.id)).where(TrustReport.status == "open")) or 0,
        "pending_candidates": await db.scalar(select(func.count(IngestionCandidate.id)).where(IngestionCandidate.status == "pending_review")) or 0,
    }
    return {"counts": counts, "opportunities_by_status": {status: count for status, count in status_rows.all()}, "events_by_type": {event_type: count for event_type, count in event_rows.all()}}


@router.post("/billing/paystack/webhook", status_code=202)
async def paystack_webhook(request: Request, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    body = await request.body()
    if not verify_paystack_signature(body, request.headers.get("x-paystack-signature")):
        raise HTTPException(status_code=401, detail="Invalid payment signature")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Payment webhook body is not valid JSON") from exc
    event_name = payload.get("event", "unknown")
    data = payload.get("data", {}) or {}
    event_id = request.headers.get("x-paystack-event-id") or f"{event_name}:{data.get('id') or data.get('reference') or payload.get('id')}"
    if not event_id:
        raise HTTPException(status_code=400, detail="Payment event has no stable identifier")
    existing = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == str(event_id)))
    if existing:
        if not existing.processed and get_settings().billing_webhook_processing_enabled:
            background_tasks.add_task(process_payment_event_by_id, existing.id)
        return {"status": "accepted"}
    event = PaymentEvent(provider_event_id=str(event_id), event_type=event_name, payload=payload, processed=False)
    db.add(event)
    await db.commit()
    if get_settings().billing_webhook_processing_enabled:
        background_tasks.add_task(process_payment_event_by_id, event.id)
    return {"status": "accepted"}
