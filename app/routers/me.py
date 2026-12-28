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
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..dependencies import current_user
from ..malware import scan_upload
from ..models import (
    ActionToken,
    EmailPreference,
    Entitlement,
    Lock,
    Move,
    Notification,
    OpportunityFeedback,
    OrganisationMembership,
    Resume,
    RunnerProfile,
    TrustReport,
    User,
)
from ..schemas import (
    AccountDeletionRequest,
    EmailPreferenceUpdate,
    NotificationResponse,
    OnboardingResponse,
    OnboardingUpdate,
    ProfileUpdate,
    ResumeResponse,
)
from ..storage import store_private_object
from .common import MAX_RESUME_BYTES, onboarding_payload

router = APIRouter()


@router.get("/me")
async def me(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "email_verified": user.email_verified,
        "has_password": bool(user.password_hash),
        "google_linked": bool(user.google_sub),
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
    user.google_sub = None
    user.avatar_url = None
    user.deleted_at = datetime.now(timezone.utc)
    user.token_version = int(user.token_version or 0) + 1  # revoke every session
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
