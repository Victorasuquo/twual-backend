import hashlib
import secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..dependencies import current_user
from ..images import ImageRejected, process_image
from ..malware import scan_upload
from ..models import (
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
from ..orgs import (
    VERIFIED_LABEL,
    audit,
    create_invitation,
    invitation_payload,
    is_publishable,
    members_payload,
    org_payload,
    slug_available,
    token_matches,
    unique_slug,
)
from ..schemas import (
    ActionTokenRequest,
    MemberRoleUpdate,
    OpportunityCreate,
    OpportunityPage,
    OpportunityResponse,
    OrganisationCreate,
    OrganisationEvidenceCreate,
    OrganisationInviteCreate,
    OrganisationUpdate,
    SourceOpportunityUpdate,
)
from ..storage import (
    read_public_object,
    store_private_object,
    store_public_object,
    validate_storage_key,
)
from .common import (
    FREE_EMAIL_DOMAINS,
    PageParams,
    is_expired,
    opportunity_payload,
    paginate,
)

router = APIRouter()

MAX_OWNED_ORGANISATIONS = 5
MANAGER_ROLES = {"owner", "admin"}
EDITOR_ROLES = {"owner", "admin", "editor"}
PUBLIC_MEDIA_PREFIXES = ("orgs/", "avatars/")
PUBLIC_MEDIA_TYPES = {"webp": "image/webp", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}


async def org_access(db: AsyncSession, org_id: str, user: User, roles: set[str] | None = None) -> tuple[Organisation, str]:
    """Return (organisation, role). Platform admins act as owners of every organisation."""
    org = await db.get(Organisation, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found")
    membership = await db.scalar(select(OrganisationMembership).where(OrganisationMembership.organisation_id == org_id, OrganisationMembership.user_id == user.id, OrganisationMembership.active.is_(True)))
    role = membership.role if membership else ("owner" if user.role == "admin" else None)
    if user.role == "admin" and role != "owner":
        role = "owner"
    if not role or (roles and role not in roles):
        raise HTTPException(status_code=403, detail="Organisation access required")
    return org, role


def require_postable(org: Organisation) -> None:
    if org.status == "suspended":
        raise HTTPException(status_code=403, detail="This organisation is suspended")
    if org.status == "rejected":
        raise HTTPException(status_code=403, detail="This organisation was not approved. Contact Twual support.")


async def active_owner_count(db: AsyncSession, org_id: str) -> int:
    return int(await db.scalar(select(func.count(OrganisationMembership.id)).where(OrganisationMembership.organisation_id == org_id, OrganisationMembership.role == "owner", OrganisationMembership.active.is_(True))) or 0)


@router.post("/sources/onboarding", status_code=201)
async def create_source(payload: OrganisationCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    if not user.email_verified:
        raise HTTPException(status_code=403, detail="Verify your email address before creating an organisation")
    domain = user.email.rsplit("@", 1)[-1].lower()
    if domain in FREE_EMAIL_DOMAINS and user.role != "admin":
        raise HTTPException(status_code=422, detail="Use an organisation or institutional email address")
    if user.role != "admin":
        owned = int(await db.scalar(select(func.count(OrganisationMembership.id)).where(OrganisationMembership.user_id == user.id, OrganisationMembership.role == "owner", OrganisationMembership.active.is_(True))) or 0)
        if owned >= MAX_OWNED_ORGANISATIONS:
            raise HTTPException(status_code=409, detail="You already own the maximum number of organisations")
    source = Organisation(
        name=payload.name.strip(), organisation_type=payload.organisation_type.strip(),
        website=str(payload.website) if payload.website else None, description=payload.description,
        country=payload.country, contact_email=None, slug=await unique_slug(db, payload.name),
        status="pending", verification_tier="listed", verified=False, socials={},
    )
    db.add(source)
    await db.flush()
    db.add(OrganisationMembership(organisation_id=source.id, user_id=user.id, role="owner"))
    verification = OrganisationVerification(organisation_id=source.id, requested_tier="verified")
    db.add(verification)
    if user.role == "runner":
        user.role = "source"  # never demote an admin (or any other elevated role)
    await db.commit()
    await db.refresh(source)
    return {**org_payload(source, "owner"), "verification_case_id": verification.id}


@router.get("/sources/mine")
async def my_sources(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = await db.execute(
        select(OrganisationMembership, Organisation)
        .join(Organisation, Organisation.id == OrganisationMembership.organisation_id)
        .where(OrganisationMembership.user_id == user.id, OrganisationMembership.active.is_(True))
        .order_by(OrganisationMembership.created_at.asc())
    )
    return [org_payload(source, membership.role) for membership, source in rows.all()]


@router.get("/public/media/{key:path}")
async def public_media(key: str) -> Response:
    """Local/proxy fallback for public-bucket objects (logos, banners). Never serves private files."""
    try:
        key = validate_storage_key(key)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Not found") from exc
    extension = key.rsplit(".", 1)[-1].lower() if "." in key else ""
    if not key.startswith(PUBLIC_MEDIA_PREFIXES) or extension not in PUBLIC_MEDIA_TYPES:
        raise HTTPException(status_code=404, detail="Not found")
    content = await read_public_object(key)
    if content is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=content, media_type=PUBLIC_MEDIA_TYPES[extension], headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/sources/invitations/{invitation_id}")
async def preview_source_invitation(invitation_id: str, token: str = Query(min_length=10, max_length=200), db: AsyncSession = Depends(get_db)) -> dict:
    """What the accept page shows before sign-in. Requires the emailed token."""
    invitation = await db.get(OrganisationInvitation, invitation_id)
    if not invitation or not token_matches(token, invitation.token_hash):
        raise HTTPException(status_code=404, detail="Invitation not found")
    org = await db.get(Organisation, invitation.organisation_id)
    status = "expired" if invitation.status == "pending" and is_expired(invitation.expires_at) else invitation.status
    return {"id": invitation.id, "email": invitation.email, "role": invitation.role, "status": status, "expires_at": invitation.expires_at, "organisation": {"id": org.id, "name": org.name, "slug": org.slug, "logo_url": org_payload(org)["logo_url"], "verified": org.verified} if org else None}


@router.post("/sources/invitations/{invitation_id}/accept")
async def accept_source_invitation(invitation_id: str, payload: ActionTokenRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    invitation = await db.get(OrganisationInvitation, invitation_id)
    if not invitation or invitation.status != "pending" or invitation.email.lower() != user.email.lower() or not token_matches(payload.token, invitation.token_hash) or is_expired(invitation.expires_at):
        raise HTTPException(status_code=400, detail="Invalid or expired organisation invitation")
    org = await db.get(Organisation, invitation.organisation_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found")
    existing = await db.scalar(select(OrganisationMembership).where(OrganisationMembership.organisation_id == invitation.organisation_id, OrganisationMembership.user_id == user.id))
    if not existing:
        db.add(OrganisationMembership(organisation_id=invitation.organisation_id, user_id=user.id, role=invitation.role))
    elif not existing.active or existing.role != "owner":
        existing.active = True
        existing.role = invitation.role
    invitation.status = "accepted"
    if user.role == "runner":
        user.role = "source"
    # The token was delivered to this address, which proves the user controls it.
    user.email_verified = True
    await db.commit()
    await db.refresh(org)
    return {"status": "accepted", "organisation_id": org.id, "role": invitation.role, "organisation": org_payload(org, invitation.role)}


@router.get("/sources/{source_id}")
async def source_detail(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    source, role = await org_access(db, source_id, user)
    verification = await db.scalar(select(OrganisationVerification).where(OrganisationVerification.organisation_id == source_id).order_by(OrganisationVerification.created_at.desc()))
    return {**org_payload(source, role), "verification_status": verification.status if verification else "not_submitted"}


@router.patch("/sources/{source_id}")
async def update_source(source_id: str, payload: OrganisationUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    source, role = await org_access(db, source_id, user, MANAGER_ROLES)
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and not changes["name"]:
        raise HTTPException(status_code=422, detail="Name cannot be empty")
    if changes.get("slug") and changes["slug"] != source.slug and not await slug_available(db, changes["slug"], source.id):
        raise HTTPException(status_code=409, detail="That profile address is taken or reserved")
    identity_before = (source.name, source.website, source.slug)
    for field, value in changes.items():
        if field == "slug" and not value:
            continue
        if field == "socials":
            value = {key: str(url) for key, url in (value or {}).items()}
        elif field == "website" and value is not None:
            value = str(value)
        elif field == "contact_email" and value is not None:
            value = str(value).lower()
        elif isinstance(value, str):
            value = value.strip() or None
        if field in {"name", "organisation_type"} and value is None:
            continue
        setattr(source, field, value)
    if source.verified and (source.name, source.website, source.slug) != identity_before:
        # The badge and auto-publish were granted to the old identity. Renaming must not carry
        # them over, or a verified org could impersonate another one without review.
        source.verified = False
        source.verification_tier = "listed"
        source.verified_at = None
        db.add(OrganisationVerification(organisation_id=source.id, requested_tier="verified"))
        audit(db, user, "identity_changed_unverified", source, {"before": list(identity_before)})
    await db.commit()
    await db.refresh(source)
    return org_payload(source, role)


async def _upload_image(source_id: str, kind: str, file: UploadFile, user: User, db: AsyncSession) -> dict:
    source, role = await org_access(db, source_id, user, MANAGER_ROLES)
    content = await file.read(5 * 1024 * 1024 + 1)
    try:
        image = process_image(content, kind)
    except ImageRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Image processing is temporarily unavailable") from exc
    try:
        await scan_upload(content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The uploaded image failed malware scanning") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Upload scanning is temporarily unavailable") from exc
    digest = hashlib.sha256(image.content).hexdigest()[:20]
    key = f"orgs/{source.id}/{kind}-{digest}.{image.extension}"
    try:
        await store_public_object(key, image.content, image.content_type)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Image storage is temporarily unavailable") from exc
    setattr(source, f"{kind}_key", key)
    await db.commit()
    await db.refresh(source)
    return org_payload(source, role)


@router.post("/sources/{source_id}/logo")
async def upload_source_logo(source_id: str, file: UploadFile = File(...), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await _upload_image(source_id, "logo", file, user, db)


@router.post("/sources/{source_id}/banner")
async def upload_source_banner(source_id: str, file: UploadFile = File(...), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await _upload_image(source_id, "banner", file, user, db)


@router.get("/sources/{source_id}/opportunities", response_model=OpportunityPage)
async def source_opportunities(
    source_id: str,
    status: str | None = Query(default=None, pattern="^(draft|pending_review|published|rejected|paused|expired)$"),
    page: PageParams = Depends(),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> OpportunityPage:
    await org_access(db, source_id, user)
    query = select(Opportunity).where(Opportunity.organisation_id == source_id)
    if status:
        query = query.where(Opportunity.status == status)
    query = query.order_by(Opportunity.created_at.desc(), Opportunity.id)
    rows, next_offset, total = await paginate(db, query, page)
    counts = {str(getattr(status, "value", status)): count for status, count in (await db.execute(
        select(Opportunity.status, func.count()).where(Opportunity.organisation_id == source_id).group_by(Opportunity.status)
    )).all()}
    return OpportunityPage(items=[opportunity_payload(item) for item in rows], next_offset=next_offset, total=total, status_counts=counts)


@router.post("/sources/{source_id}/evidence", status_code=201)
async def source_evidence(source_id: str, payload: OrganisationEvidenceCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await org_access(db, source_id, user, MANAGER_ROLES)
    evidence = OrganisationEvidence(organisation_id=source_id, evidence_type=payload.evidence_type, reference=payload.reference)
    db.add(evidence)
    await db.commit()
    return {"id": evidence.id, "status": evidence.status}


@router.get("/sources/{source_id}/evidence")
async def list_source_evidence(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    await org_access(db, source_id, user, MANAGER_ROLES)
    rows = await db.scalars(select(OrganisationEvidence).where(OrganisationEvidence.organisation_id == source_id).order_by(OrganisationEvidence.created_at.desc()))
    return [{"id": item.id, "evidence_type": item.evidence_type, "reference": item.reference, "status": item.status, "created_at": item.created_at} for item in rows.all()]


@router.post("/sources/{source_id}/members/invite", status_code=201)
async def invite_source_member(source_id: str, payload: OrganisationInviteCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    source, role = await org_access(db, source_id, user, MANAGER_ROLES)
    if payload.role == "owner" and role != "owner":
        raise HTTPException(status_code=403, detail="Only an owner can invite another owner")
    email = payload.email.lower()
    member = await db.scalar(select(OrganisationMembership).join(User, User.id == OrganisationMembership.user_id).where(OrganisationMembership.organisation_id == source_id, OrganisationMembership.active.is_(True), func.lower(User.email) == email))
    if member:
        raise HTTPException(status_code=409, detail="This person is already a member")
    invitation, raw = await create_invitation(db, source, email, payload.role, user)
    await db.commit()
    return invitation_payload(invitation, raw)


@router.get("/sources/{source_id}/invitations")
async def source_invitations(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    await org_access(db, source_id, user, MANAGER_ROLES)
    rows = await db.scalars(select(OrganisationInvitation).where(OrganisationInvitation.organisation_id == source_id, OrganisationInvitation.status == "pending").order_by(OrganisationInvitation.created_at.desc()))
    return [invitation_payload(item) for item in rows.all() if not is_expired(item.expires_at)]


@router.delete("/sources/{source_id}/invitations/{invitation_id}", status_code=204)
async def revoke_source_invitation(source_id: str, invitation_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> Response:
    _, role = await org_access(db, source_id, user, MANAGER_ROLES)
    invitation = await db.scalar(select(OrganisationInvitation).where(OrganisationInvitation.id == invitation_id, OrganisationInvitation.organisation_id == source_id))
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitation not found")
    if invitation.role == "owner" and role != "owner":
        raise HTTPException(status_code=403, detail="Only an owner can revoke an owner invitation")
    invitation.status = "revoked"
    await db.commit()
    return Response(status_code=204)


@router.get("/sources/{source_id}/members")
async def source_members(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    await org_access(db, source_id, user, MANAGER_ROLES)
    return await members_payload(db, source_id)


async def _target_membership(db: AsyncSession, source_id: str, member_user_id: str) -> OrganisationMembership:
    membership = await db.scalar(select(OrganisationMembership).where(OrganisationMembership.organisation_id == source_id, OrganisationMembership.user_id == member_user_id, OrganisationMembership.active.is_(True)))
    if not membership:
        raise HTTPException(status_code=404, detail="Member not found")
    return membership


@router.patch("/sources/{source_id}/members/{member_user_id}")
async def change_member_role(source_id: str, member_user_id: str, payload: MemberRoleUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    _, role = await org_access(db, source_id, user, MANAGER_ROLES)
    target = await _target_membership(db, source_id, member_user_id)
    if role != "owner" and (target.role == "owner" or payload.role == "owner"):
        raise HTTPException(status_code=403, detail="Only an owner can change owner roles")
    if target.role == "owner" and payload.role != "owner" and await active_owner_count(db, source_id) <= 1:
        raise HTTPException(status_code=409, detail="An organisation must keep at least one owner")
    target.role = payload.role
    await db.commit()
    return await members_payload(db, source_id)


@router.delete("/sources/{source_id}/members/{member_user_id}", status_code=204)
async def remove_member(source_id: str, member_user_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> Response:
    if member_user_id == user.id:
        _, role = await org_access(db, source_id, user)  # anyone may leave
    else:
        _, role = await org_access(db, source_id, user, MANAGER_ROLES)
    target = await _target_membership(db, source_id, member_user_id)
    if target.role == "owner" and member_user_id != user.id and role != "owner":
        raise HTTPException(status_code=403, detail="Only an owner can remove an owner")
    if target.role == "owner" and await active_owner_count(db, source_id) <= 1:
        raise HTTPException(status_code=409, detail="An organisation must keep at least one owner")
    target.active = False
    await db.commit()
    return Response(status_code=204)


@router.post("/sources/{source_id}/opportunities", response_model=OpportunityResponse, status_code=201)
async def source_opportunity(source_id: str, payload: OpportunityCreate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    source, _ = await org_access(db, source_id, user, EDITOR_ROLES)
    require_postable(source)
    item = Opportunity(**payload.model_dump(), organisation_id=source.id, status=OpportunityStatus.DRAFT)
    item.application_url = str(item.application_url)
    item.source_url = str(item.source_url)
    item.fit_metadata = {"source": {"name": source.name, "tier": VERIFIED_LABEL if source.verified else "Reviewed Source", "initials": "".join(word[0] for word in source.name.split()[:2]).upper() or "TS"}}
    db.add(item)
    await db.flush()
    prior_posts = int(await db.scalar(select(func.count()).select_from(OpportunitySubmission).where(OpportunitySubmission.organisation_id == source.id)) or 0)
    db.add(OpportunitySubmission(opportunity_id=item.id, organisation_id=source.id, submitted_by_user_id=user.id, first_post=prior_posts == 0))
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.patch("/sources/{source_id}/opportunities/{opportunity_id}", response_model=OpportunityResponse)
async def update_source_opportunity(source_id: str, opportunity_id: str, payload: SourceOpportunityUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    await org_access(db, source_id, user, EDITOR_ROLES)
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
    await org_access(db, source_id, user, MANAGER_ROLES)
    item = await db.scalar(select(Opportunity).where(Opportunity.id == opportunity_id, Opportunity.organisation_id == source_id))
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    item.status = OpportunityStatus.PAUSED
    await db.commit()
    return {"status": "paused", "opportunity_id": opportunity_id}


@router.post("/sources/{source_id}/opportunities/{opportunity_id}/submit", response_model=OpportunityResponse)
async def submit_source_opportunity(source_id: str, opportunity_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    source, _ = await org_access(db, source_id, user, EDITOR_ROLES)
    require_postable(source)
    item = await db.scalar(select(Opportunity).where(Opportunity.id == opportunity_id, Opportunity.organisation_id == source_id))
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity submission not found")
    if item.status not in {OpportunityStatus.DRAFT, OpportunityStatus.REJECTED}:
        raise HTTPException(status_code=409, detail="Only drafts and rejected opportunities can be submitted")
    if not is_publishable(item):
        raise HTTPException(status_code=422, detail="The deadline for this opportunity has passed")
    if source.verified and source.status == "active":
        item.status = OpportunityStatus.PUBLISHED
        item.verification_label = VERIFIED_LABEL
        item.published_at = datetime.now(timezone.utc)
    else:
        item.status = OpportunityStatus.PENDING_REVIEW
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.get("/sources/{source_id}/analytics")
async def source_analytics(source_id: str, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    await org_access(db, source_id, user, {"owner", "admin", "analyst"})
    from sqlalchemy import distinct

    from ..models import OpportunityView

    rows = await db.execute(
        select(OpportunityEvent.event_type, OpportunityEvent.opportunity_id, func.count())
        .where(OpportunityEvent.organisation_id == source_id)
        .group_by(OpportunityEvent.event_type, OpportunityEvent.opportunity_id)
    )
    totals: dict[str, int] = {}
    by_opportunity: dict[str, dict[str, int]] = {}
    for event_type, opportunity_id, count in rows.all():
        totals[event_type] = totals.get(event_type, 0) + count
        by_opportunity.setdefault(opportunity_id, {})[event_type] = count
    org_opportunities = select(Opportunity.id).where(Opportunity.organisation_id == source_id)
    view_rows = await db.execute(
        select(OpportunityView.opportunity_id, func.count(), func.count(distinct(OpportunityView.user_id)))
        .where(OpportunityView.opportunity_id.in_(org_opportunities))
        .group_by(OpportunityView.opportunity_id)
    )
    for opportunity_id, views, unique in view_rows.all():
        by_opportunity.setdefault(opportunity_id, {}).update({"views": views, "unique_viewers": unique})
    totals["views"] = totals.get("views", 0) + sum(item.get("views", 0) for item in by_opportunity.values())
    totals["unique_viewers"] = await db.scalar(
        select(func.count(distinct(OpportunityView.user_id))).where(OpportunityView.opportunity_id.in_(org_opportunities))
    ) or 0
    # Counts by status and the 8 most-viewed posts, so the overview never needs the full post list.
    status_counts = {str(status.value if hasattr(status, "value") else status): count for status, count in (await db.execute(
        select(Opportunity.status, func.count()).where(Opportunity.organisation_id == source_id).group_by(Opportunity.status)
    )).all()}
    top_ids = [item_id for item_id, _ in sorted(by_opportunity.items(), key=lambda pair: pair[1].get("views", 0), reverse=True)[:8]]
    found = {row.id: row for row in (await db.execute(select(Opportunity.id, Opportunity.title, Opportunity.status).where(Opportunity.id.in_(top_ids), Opportunity.organisation_id == source_id))).all()} if top_ids else {}
    top = [{"id": item_id, "title": found[item_id].title, "status": str(getattr(found[item_id].status, "value", found[item_id].status)), "stats": by_opportunity[item_id]} for item_id in top_ids if item_id in found]
    return {"organisation_id": source_id, "totals": totals, "by_opportunity": by_opportunity, "status_counts": status_counts, "top": top}


@router.post("/sources/{source_id}/opportunities/{opportunity_id}/media", status_code=201)
async def add_opportunity_media(source_id: str, opportunity_id: str, file: UploadFile = File(...), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await org_access(db, source_id, user, EDITOR_ROLES)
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
    safe_name = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in Path(file.filename or "media").name)[:120] or "media"
    storage_key = f"opportunities/{opportunity_id}/{secrets.token_urlsafe(12)}-{safe_name}"
    await store_private_object(storage_key, content, file.content_type)
    media = OpportunityMedia(opportunity_id=opportunity_id, media_type=file.content_type, storage_key=storage_key)
    db.add(media)
    await db.commit()
    return {"id": media.id, "storage_key": storage_key, "status": "stored"}
