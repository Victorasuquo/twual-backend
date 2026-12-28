import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import get_db
from ..dependencies import current_user
from ..malware import scan_upload
from ..models import (
    EmailDelivery,
    Opportunity,
    OpportunityEvent,
    OpportunityMedia,
    OpportunityStatus,
    OpportunitySubmission,
    Organisation,
    OrganisationEvidence,
    OrganisationInvitation,
    OrganisationMembership,
    OrganisationVerification,
    User,
)
from ..providers import send_resend_email
from ..schemas import (
    ActionTokenRequest,
    OpportunityCreate,
    OpportunityResponse,
    OrganisationCreate,
    OrganisationEvidenceCreate,
    OrganisationInviteCreate,
    SourceOpportunityUpdate,
)
from ..storage import store_private_object
from .common import (
    FREE_EMAIL_DOMAINS,
    is_expired,
    opportunity_payload,
    organisation_member,
)

router = APIRouter()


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
