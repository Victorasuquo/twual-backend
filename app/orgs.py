"""Organisation (Source) helpers: payloads, slugs, invitations, and verification inheritance.

Verification inheritance:
- verify: verified=True, status=active, tier "verified"; pending_review opportunities publish with
  the label "Verified Source" and pending reels publish. Later submissions publish immediately.
- suspend: status=suspended; published opportunities are paused and published reels rejected
  (the ids are kept in the audit log so reinstate can restore exactly those).
- reject: like suspend, and also removes verification (status=rejected).
- reinstate: restores what the last suspension took down; status returns to active (verified)
  or pending.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .models import (
    AuditLog,
    Opportunity,
    OpportunityStatus,
    Organisation,
    OrganisationEvidence,
    OrganisationInvitation,
    OrganisationMembership,
    Reel,
    User,
)
from .notify import send_template
from .storage import public_url

VERIFIED_LABEL = "Verified Source"
REVIEWED_LABEL = "Reviewed Source"
INVITE_TTL = timedelta(days=7)
RESERVED_SLUGS = {
    "about", "account", "admin", "api", "app", "assets", "auth", "billing", "blog", "contact",
    "dashboard", "edit", "help", "login", "logout", "me", "media", "new", "null", "o", "onboard",
    "organisations", "organizations", "orgs", "partners", "pricing", "privacy", "public", "r",
    "reels", "refunds", "root", "s", "settings", "signin", "signup", "static", "stories",
    "support", "system", "terms", "trust", "twual", "undefined", "www",
}
_SLUG_CLEAN = re.compile(r"[^a-z0-9]+")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def org_payload(org: Organisation, role: str | None = None) -> dict:
    payload = {
        "id": org.id, "slug": org.slug, "name": org.name, "organisation_type": org.organisation_type,
        "description": org.description, "website": org.website, "country": org.country,
        "contact_email": org.contact_email, "socials": org.socials or {},
        "logo_url": public_url(org.logo_key), "banner_url": public_url(org.banner_key),
        "verified": bool(org.verified), "verification_tier": org.verification_tier, "status": org.status,
        "verified_at": org.verified_at, "created_at": org.created_at,
    }
    if role is not None:
        payload["role"] = role
    return payload


def slugify(value: str) -> str:
    slug = _SLUG_CLEAN.sub("-", value.lower()).strip("-")[:60].strip("-")
    return slug if len(slug) >= 3 else f"{slug or 'org'}-{secrets.token_hex(2)}"


async def slug_available(db: AsyncSession, slug: str, exclude_id: str | None = None) -> bool:
    if slug in RESERVED_SLUGS:
        return False
    query = select(Organisation.id).where(Organisation.slug == slug)
    if exclude_id:
        query = query.where(Organisation.id != exclude_id)
    return await db.scalar(query) is None


async def unique_slug(db: AsyncSession, name: str) -> str:
    base = slugify(name)
    if base in RESERVED_SLUGS:
        base = f"{base}-org"
    candidate = base
    for _ in range(20):
        if await slug_available(db, candidate):
            return candidate
        candidate = f"{base[:52]}-{secrets.token_hex(3)}"
    raise RuntimeError("Could not allocate an organisation slug")


def email_domain(email: str | None) -> str:
    return (email or "").rsplit("@", 1)[-1].lower().strip()


def website_domain(website: str | None) -> str:
    if not website:
        return ""
    host = (urlsplit(website).hostname or "").lower()
    return host.removeprefix("www.")


def domains_match(email: str | None, website: str | None) -> bool:
    domain, site = email_domain(email), website_domain(website)
    if not domain or not site:
        return False
    return domain == site or domain.endswith(f".{site}") or site.endswith(f".{domain}")


def frontend_link(path: str) -> str:
    return f"{get_settings().frontend_url.rstrip('/')}{path}"


def dev_tokens_exposed() -> bool:
    settings = get_settings()
    return bool(settings.expose_dev_tokens and settings.database_url.startswith("sqlite"))


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def token_matches(raw: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_token(raw), expected_hash)


async def create_invitation(db: AsyncSession, org: Organisation, email: str, role: str, inviter: User | None) -> tuple[OrganisationInvitation, str]:
    """Create a fresh invitation (revoking older pending ones for the same email) and email it."""
    email = email.lower().strip()
    previous = await db.scalars(select(OrganisationInvitation).where(OrganisationInvitation.organisation_id == org.id, func.lower(OrganisationInvitation.email) == email, OrganisationInvitation.status == "pending"))
    for item in previous.all():
        item.status = "revoked"
    raw = secrets.token_urlsafe(32)
    invitation = OrganisationInvitation(organisation_id=org.id, email=email, role=role, token_hash=hash_token(raw), status="pending", expires_at=now_utc() + INVITE_TTL)
    db.add(invitation)
    await db.flush()
    link = frontend_link(f"/partners/accept?invitation={invitation.id}&token={raw}")
    await send_template(db, email, "source_invite", {"org_name": org.name, "inviter_name": inviter.full_name if inviter else "The Twual team", "role": role, "link": link})
    return invitation, raw


def invitation_payload(invitation: OrganisationInvitation, raw_token: str | None = None) -> dict:
    payload = {"id": invitation.id, "email": invitation.email, "role": invitation.role, "status": invitation.status, "expires_at": invitation.expires_at, "created_at": invitation.created_at}
    if raw_token and dev_tokens_exposed():
        payload["invite_token"] = raw_token
    return payload


async def owner_recipients(db: AsyncSession, org: Organisation) -> list[tuple[str, User | None]]:
    rows = await db.execute(select(User).join(OrganisationMembership, OrganisationMembership.user_id == User.id).where(OrganisationMembership.organisation_id == org.id, OrganisationMembership.active.is_(True), OrganisationMembership.role == "owner"))
    recipients: list[tuple[str, User | None]] = [(user.email, user) for user in rows.scalars().all()]
    if not recipients and org.contact_email:
        recipients.append((org.contact_email, None))
    return recipients


async def email_owners(db: AsyncSession, org: Organisation, template: str, context: dict) -> int:
    recipients = await owner_recipients(db, org)
    for address, user in recipients:
        await send_template(db, address, template, {"org_name": org.name, **context}, user=user)
    return len(recipients)


async def members_payload(db: AsyncSession, org_id: str) -> list[dict]:
    rows = await db.execute(select(OrganisationMembership, User).join(User, User.id == OrganisationMembership.user_id).where(OrganisationMembership.organisation_id == org_id, OrganisationMembership.active.is_(True)).order_by(OrganisationMembership.created_at.asc()))
    return [{"user_id": member.user_id, "email": user.email, "full_name": user.full_name, "role": member.role} for member, user in rows.all()]


async def admin_org_item(db: AsyncSession, org: Organisation) -> dict:
    members = await members_payload(db, org.id)
    evidence = await db.scalars(select(OrganisationEvidence).where(OrganisationEvidence.organisation_id == org.id).order_by(OrganisationEvidence.created_at.desc()))
    opportunities = int(await db.scalar(select(func.count(Opportunity.id)).where(Opportunity.organisation_id == org.id)) or 0)
    published = int(await db.scalar(select(func.count(Opportunity.id)).where(Opportunity.organisation_id == org.id, Opportunity.status == OpportunityStatus.PUBLISHED)) or 0)
    reels = int(await db.scalar(select(func.count(Reel.id)).where(Reel.organisation_id == org.id)) or 0)
    emails = [member["email"] for member in members] + ([org.contact_email] if org.contact_email else [])
    pending_invites = await db.scalars(select(OrganisationInvitation).where(OrganisationInvitation.organisation_id == org.id, OrganisationInvitation.status == "pending"))
    return {
        **org_payload(org),
        "members": members,
        "evidence": [{"id": item.id, "evidence_type": item.evidence_type, "reference": item.reference, "status": item.status, "created_at": item.created_at} for item in evidence.all()],
        "pending_invitations": [invitation_payload(item) for item in pending_invites.all()],
        "domain_match": any(domains_match(email, org.website) for email in emails),
        "counts": {"opportunities": opportunities, "published": published, "reels": reels},
    }


def audit(db: AsyncSession, actor: User | None, action: str, org: Organisation, metadata: dict | None = None) -> None:
    db.add(AuditLog(actor_id=actor.id if actor else None, action=action, entity_type="organisation", entity_id=org.id, metadata_json=metadata or {}))


def is_publishable(item: Opportunity) -> bool:
    deadline = item.deadline
    if deadline and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return not deadline or deadline > now_utc()


async def verify_organisation(db: AsyncSession, org: Organisation, actor: User, tier: str = "verified") -> dict:
    now = now_utc()
    org.verified = True
    org.verified_at = now
    org.verified_by = actor.id
    org.status = "active"
    org.verification_tier = tier or "verified"
    published, expired = [], []
    pending = await db.scalars(select(Opportunity).where(Opportunity.organisation_id == org.id, Opportunity.status == OpportunityStatus.PENDING_REVIEW))
    for item in pending.all():
        if is_publishable(item):
            item.status = OpportunityStatus.PUBLISHED
            item.verification_label = VERIFIED_LABEL
            item.published_at = item.published_at or now
            published.append(item.id)
        else:
            item.status = OpportunityStatus.EXPIRED
            expired.append(item.id)
    live = await db.scalars(select(Opportunity).where(Opportunity.organisation_id == org.id, Opportunity.status == OpportunityStatus.PUBLISHED))
    for item in live.all():
        item.verification_label = VERIFIED_LABEL
    reels = await db.scalars(select(Reel).where(Reel.organisation_id == org.id, Reel.status == "pending"))
    reel_ids = []
    for reel in reels.all():
        reel.status = "published"
        reel.published_at = reel.published_at or now
        reel_ids.append(reel.id)
    changes = {"published_opportunities": published, "expired_opportunities": expired, "published_reels": reel_ids}
    audit(db, actor, "organisation.verified", org, {"tier": org.verification_tier, **changes})
    return changes


async def take_down_organisation(db: AsyncSession, org: Organisation, actor: User, reason: str, *, status: str) -> dict:
    """Suspend (kill switch) or reject: unpublish everything the organisation has live."""
    org.status = status
    if status == "rejected":
        org.verified = False
        org.verification_tier = "listed"
    opportunities = await db.scalars(select(Opportunity).where(Opportunity.organisation_id == org.id, Opportunity.status == OpportunityStatus.PUBLISHED))
    paused = []
    for item in opportunities.all():
        item.status = OpportunityStatus.PAUSED
        if status == "rejected":
            item.verification_label = REVIEWED_LABEL
        paused.append(item.id)
    reels = await db.scalars(select(Reel).where(Reel.organisation_id == org.id, Reel.status == "published"))
    hidden = []
    for reel in reels.all():
        reel.status = "rejected"
        hidden.append(reel.id)
    changes = {"paused_opportunities": paused, "hidden_reels": hidden}
    audit(db, actor, f"organisation.{status}", org, {"reason": reason, **changes})
    return changes


async def reinstate_organisation(db: AsyncSession, org: Organisation, actor: User) -> dict:
    last = await db.scalar(select(AuditLog).where(AuditLog.entity_type == "organisation", AuditLog.entity_id == org.id, AuditLog.action.in_(["organisation.suspended", "organisation.rejected"])).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()))
    metadata = last.metadata_json if last else {}
    restored, restored_reels = [], []
    for opportunity_id in metadata.get("paused_opportunities", []):
        item = await db.get(Opportunity, opportunity_id)
        if item and item.status == OpportunityStatus.PAUSED:
            if is_publishable(item):
                item.status = OpportunityStatus.PUBLISHED
                restored.append(item.id)
            else:
                item.status = OpportunityStatus.EXPIRED
    for reel_id in metadata.get("hidden_reels", []):
        reel = await db.get(Reel, reel_id)
        if reel and reel.status == "rejected":
            reel.status = "published"
            restored_reels.append(reel.id)
    org.status = "active" if org.verified else "pending"
    changes = {"restored_opportunities": restored, "restored_reels": restored_reels}
    audit(db, actor, "organisation.reinstated", org, changes)
    return changes
