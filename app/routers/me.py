import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import cv_parse
from ..db import get_db
from ..dependencies import current_user
from ..malware import scan_upload
from ..models import (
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
from ..schemas import (
    AccountDeletionRequest,
    EmailPreferenceUpdate,
    NotificationResponse,
    OnboardingResponse,
    OnboardingUpdate,
    ProfileUpdate,
    ResumeApplyRequest,
    ResumeResponse,
)
from ..storage import read_private_object, store_private_object
from .common import MAX_RESUME_BYTES, apply_profile_update, onboarding_payload, profile_payload

router = APIRouter()


async def _profile(user: User, db: AsyncSession) -> RunnerProfile:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    if not profile:
        profile = RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={}, completion_percent=0)
        db.add(profile)
    return profile


@router.get("/me")
async def me(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "email_verified": bool(user.email_verified),
        "avatar_url": user.avatar_url,
        "has_password": bool(user.password_hash),
        "google_linked": bool(user.google_sub),
        "profile": profile_payload(profile),
    }


@router.patch("/me")
async def update_me(payload: ProfileUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    profile = await _profile(user, db)
    apply_profile_update(profile, payload.model_dump(exclude_unset=True))
    await db.commit()
    await db.refresh(profile)
    return {"profile": profile_payload(profile)}


@router.get("/me/onboarding", response_model=OnboardingResponse)
async def get_onboarding(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OnboardingResponse:
    return await onboarding_payload(user, db)


@router.patch("/me/onboarding", response_model=OnboardingResponse)
async def update_onboarding(payload: OnboardingUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OnboardingResponse:
    profile = await _profile(user, db)
    values = payload.profile.model_dump(exclude_unset=True) if payload.profile else {}
    if payload.constraints is not None:
        values["constraints"] = payload.constraints
    apply_profile_update(profile, values)
    await db.commit()
    return await onboarding_payload(user, db)


def _display_filename(filename: str | None, kind: str) -> str:
    """A safe, readable name for display; the storage key never uses it."""
    name = Path(filename or "").name
    name = re.sub(r"[^A-Za-z0-9 ._()-]+", "", name).strip(" .")[:120]
    return name or f"cv.{kind}"


@router.post("/me/resume", response_model=ResumeResponse, status_code=201)
async def upload_resume(file: UploadFile = File(...), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> ResumeResponse:
    content = await file.read(MAX_RESUME_BYTES + 1)
    if len(content) > MAX_RESUME_BYTES:
        raise HTTPException(status_code=413, detail="CV must be 5MB or smaller")
    if not content:
        raise HTTPException(status_code=422, detail="The uploaded file is empty")
    kind = cv_parse.detect_kind(content)
    if kind is None:
        raise HTTPException(status_code=415, detail="Upload your CV as a PDF or DOCX file")
    try:
        await scan_upload(content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The uploaded CV failed malware scanning") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="CV scanning is temporarily unavailable") from exc
    mime = cv_parse.PDF_MIME if kind == "pdf" else cv_parse.DOCX_MIME
    storage_key = f"resumes/{user.id}/{secrets.token_hex(12)}.{kind}"
    await store_private_object(storage_key, content, mime)
    resume = Resume(user_id=user.id, filename=_display_filename(file.filename, kind), storage_key=storage_key, mime_type=mime, size_bytes=len(content), parse_status="uploaded", extracted_facts={})
    db.add(resume)
    await db.commit()
    await db.refresh(resume)
    return ResumeResponse.model_validate(resume)


async def _own_resume(resume_id: str, user: User, db: AsyncSession) -> Resume:
    resume = await db.scalar(select(Resume).where(Resume.id == resume_id, Resume.user_id == user.id))
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")
    return resume


def _suggestions(facts: dict, profile: RunnerProfile | None) -> dict:
    """What the CV adds beyond the current profile; the Runner accepts or rejects each item."""
    have_skills = {str(value).lower() for value in (profile.skills if profile else []) or []}
    have_interests = set((profile.interests if profile else []) or [])
    education = (profile.constraints or {}).get("education_level") if profile else None
    return {
        "skills": [value for value in facts.get("skills", []) if value.lower() not in have_skills],
        "interests": [value for value in facts.get("interests", []) if value not in have_interests],
        "career_stage": facts.get("career_stage") if facts.get("career_stage") and facts.get("career_stage") != (profile.career_stage if profile else None) else None,
        "education_level": facts.get("education_level") if facts.get("education_level") and facts.get("education_level") != education else None,
        "fields": facts.get("fields", []),
        "languages": facts.get("languages", []),
        "years_experience": facts.get("years_experience"),
    }


@router.post("/me/resume/{resume_id}/parse")
async def parse_resume(resume_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    resume = await _own_resume(resume_id, user, db)
    try:
        content = await read_private_object(resume.storage_key)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Your CV could not be read from storage. Try again shortly.") from exc
    try:
        text = await cv_parse.extract_text(content)
    except cv_parse.ParserUnavailable as exc:
        raise HTTPException(status_code=503, detail="CV reading is temporarily unavailable. You can fill your profile by hand.") from exc
    except cv_parse.CVParseError as exc:
        resume.parse_status = "failed"
        resume.extracted_facts = {"error": str(exc), "parsed_at": datetime.now(timezone.utc).isoformat()}
        await db.commit()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    facts = cv_parse.analyse(text)
    if not text.strip():
        facts["warning"] = "No readable text was found. Scanned CVs (images) cannot be read yet."
    resume.parse_status = "needs_review"
    resume.extracted_facts = facts
    await db.commit()
    await db.refresh(resume)
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    return {**ResumeResponse.model_validate(resume).model_dump(), "suggestions": _suggestions(facts, profile)}


@router.post("/me/resume/{resume_id}/apply")
async def apply_resume(resume_id: str, payload: ResumeApplyRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Merge only the suggestions the Runner confirmed into their profile. Never removes values."""
    resume = await _own_resume(resume_id, user, db)
    if resume.parse_status not in {"needs_review", "applied"}:
        raise HTTPException(status_code=409, detail="Parse this CV before applying its suggestions")
    profile = await _profile(user, db)
    values: dict = {}
    if payload.skills:
        merged = list(profile.skills or [])
        for skill in payload.skills:
            if skill.lower() not in {value.lower() for value in merged}:
                merged.append(skill)
        values["skills"] = merged[:60]
    if payload.interests:
        merged = list(profile.interests or [])
        values["interests"] = [*merged, *(value for value in payload.interests if value not in merged)][:40]
    if payload.career_stage:
        values["career_stage"] = payload.career_stage
    if payload.education_level:
        values["education_level"] = payload.education_level
    apply_profile_update(profile, values)
    resume.parse_status = "applied"
    resume.extracted_facts = {**(resume.extracted_facts or {}), "applied_at": datetime.now(timezone.utc).isoformat()}
    await db.commit()
    await db.refresh(profile)
    return {"profile": profile_payload(profile)}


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
    steps = (await db.scalars(select(MoveStep).where(MoveStep.user_id == user.id).order_by(MoveStep.created_at))).all()
    feedback = (await db.scalars(select(OpportunityFeedback).where(OpportunityFeedback.user_id == user.id))).all()
    cvs = (await db.scalars(select(Resume).where(Resume.user_id == user.id))).all()
    preferences = await db.scalar(select(EmailPreference).where(EmailPreference.user_id == user.id))
    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "user": {"id": user.id, "email": user.email, "full_name": user.full_name, "email_verified": bool(user.email_verified), "created_at": user.created_at.isoformat()},
        "profile": {key: value for key, value in (profile_payload(profile) or {}).items() if key != "id"} if profile else None,
        "resumes": [{"filename": item.filename, "size_bytes": item.size_bytes, "parse_status": item.parse_status, "extracted_facts": item.extracted_facts, "created_at": item.created_at.isoformat()} for item in cvs],
        "locks": [{"opportunity_id": item.opportunity_id, "created_at": item.created_at.isoformat()} for item in locks],
        "moves": [{"opportunity_id": item.opportunity_id, "status": item.status, "notes": item.notes, "created_at": item.created_at.isoformat()} for item in moves],
        "trail": [{"opportunity_id": item.opportunity_id, "status": item.status, "notes": item.notes, "created_at": item.created_at.isoformat()} for item in steps],
        "feedback": [{"opportunity_id": item.opportunity_id, "action": item.action, "created_at": item.created_at.isoformat()} for item in feedback],
        "email_preferences": {"transactional": preferences.transactional, "opportunity_digest": preferences.opportunity_digest, "deadline_reminders": preferences.deadline_reminders, "source_updates": preferences.source_updates} if preferences else None,
    }


@router.delete("/me", status_code=204)
async def delete_account(payload: AccountDeletionRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> None:
    """Redact personal data while retaining minimum financial/audit records."""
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
    user.email_verified = False
    user.token_version = (user.token_version or 0) + 1
    user.deleted_at = datetime.now(timezone.utc)
    await db.commit()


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
