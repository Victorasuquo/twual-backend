"""Logged-out surfaces: share links, public opportunity/reel pages, OG metadata, site metrics
(workstream D). Nothing here returns fit scores or another user's data."""
from __future__ import annotations

import re

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import get_db
from ..models import (
    Opportunity,
    OpportunityEvent,
    OpportunityStatus,
    Organisation,
    Reel,
    ShareLink,
    User,
)
from ..quota import admit
from ..reels import (
    opportunity_organisation_id,
    optional_user,
    organisation_payload,
    reel_payload,
    visible_reels_query,
)
from ..schemas import (
    OgResponse,
    ReelResponse,
    ShareCreate,
    ShareLinkResponse,
    ShareResolveResponse,
    SiteMetricsResponse,
)
from ..site_metrics import is_stale, refresh_if_due, site_metrics
from ..storage import public_url
from .common import MAX_PAGE, PageParams, opportunity_payload, paginate

router = APIRouter()

CODE = re.compile(r"^[A-Za-z0-9]{4,16}$")
DEFAULT_OG_IMAGE = "/og.png"


def _frontend() -> str:
    return get_settings().frontend_url.rstrip("/")


def _target_url(target_type: str, share_code: str) -> str:
    return f"{_frontend()}/{'o' if target_type == 'opportunity' else 'r'}/{share_code}"


def _not_found(what: str = "Not found") -> HTTPException:
    return HTTPException(status_code=404, detail=what)


async def _public_opportunity(db: AsyncSession, *, opportunity_id: str | None = None, share_code: str | None = None) -> tuple[Opportunity, Organisation | None]:
    """A published opportunity whose organisation (if any) is not suspended, else 404."""
    if share_code is not None and not CODE.match(share_code):
        raise _not_found("Opportunity not found")
    query = select(Opportunity).where(Opportunity.status == OpportunityStatus.PUBLISHED)
    query = query.where(Opportunity.id == opportunity_id) if opportunity_id else query.where(Opportunity.share_code == share_code)
    item = await db.scalar(query)
    if not item:
        raise _not_found("Opportunity not found")
    org_id = await opportunity_organisation_id(db, item)
    org = await db.get(Organisation, org_id) if org_id else None
    if org and org.status == "suspended":
        raise _not_found("Opportunity not found")
    return item, org


async def _public_reel(db: AsyncSession, *, reel_id: str | None = None, share_code: str | None = None) -> Reel:
    if share_code is not None and not CODE.match(share_code):
        raise _not_found("Reel not found")
    reel = await db.scalar(visible_reels_query().where(Reel.id == reel_id if reel_id else Reel.share_code == share_code))
    if not reel:
        raise _not_found("Reel not found")
    return reel


async def _target_share_code(db: AsyncSession, target_type: str, target_id: str) -> str:
    if target_type == "opportunity":
        item, _ = await _public_opportunity(db, opportunity_id=target_id)
        return item.share_code
    return (await _public_reel(db, reel_id=target_id)).share_code


# --- Sharing -----------------------------------------------------------------------------------
async def _require_can_share_opportunity(db: AsyncSession, user: User | None, opportunity_id: str) -> None:
    """A share link is a capability that opens one opportunity logged out, so only someone who can
    already see it may mint one: an admin, a member of the owning organisation, a Pro Runner, or a
    free Runner who has unlocked it (an OpportunityView row). Otherwise /share would be a way
    around the daily quota for every locked teaser."""
    from ..models import OpportunityView, OrganisationMembership
    from ..quota import is_pro

    if user is None:
        raise HTTPException(status_code=401, detail="Sign in to share an opportunity")
    if user.role == "admin" or await is_pro(db, user):
        return
    item, _ = await _public_opportunity(db, opportunity_id=opportunity_id)
    org_id = await opportunity_organisation_id(db, item)
    if org_id and await db.scalar(select(OrganisationMembership.id).where(
        OrganisationMembership.organisation_id == org_id, OrganisationMembership.user_id == user.id,
        OrganisationMembership.active.is_(True)).limit(1)):
        return
    if await db.scalar(select(OpportunityView.id).where(OpportunityView.user_id == user.id, OpportunityView.opportunity_id == opportunity_id).limit(1)):
        return
    raise HTTPException(status_code=402, detail="Unlock this opportunity before sharing it")



@router.post("/share", status_code=201, response_model=ShareLinkResponse)
async def create_share(payload: ShareCreate, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> ShareLinkResponse:
    if payload.target_type == "opportunity":
        await _require_can_share_opportunity(db, user, payload.target_id)
    share_code = await _target_share_code(db, payload.target_type, payload.target_id)
    query = select(ShareLink).where(ShareLink.target_type == payload.target_type, ShareLink.target_id == payload.target_id)
    query = query.where(ShareLink.sharer_user_id == user.id if user else ShareLink.sharer_user_id.is_(None))
    query = query.where(ShareLink.channel == payload.channel if payload.channel else ShareLink.channel.is_(None))
    link = await db.scalar(query.limit(1))
    if not link:
        link = ShareLink(target_type=payload.target_type, target_id=payload.target_id, sharer_user_id=user.id if user else None, channel=payload.channel)
        db.add(link)
        await db.flush()
    if payload.target_type == "opportunity":
        item = await db.get(Opportunity, payload.target_id)
        db.add(OpportunityEvent(
            opportunity_id=payload.target_id,
            organisation_id=await opportunity_organisation_id(db, item) if item else None,
            user_id=user.id if user else None,
            event_type="share",
            metadata_json={"channel": payload.channel, "code": link.code},
        ))
    await db.commit()
    return ShareLinkResponse(code=link.code, url=f"{_frontend()}/s/{link.code}", target_url=_target_url(payload.target_type, share_code), target_type=payload.target_type, share_code=share_code)


async def _resolve_link(db: AsyncSession, code: str) -> tuple[ShareLink, str]:
    if not CODE.match(code):
        raise _not_found("Share link not found")
    link = await db.scalar(select(ShareLink).where(ShareLink.code == code))
    if not link:
        raise _not_found("Share link not found")
    return link, await _target_share_code(db, link.target_type, link.target_id)


@router.get("/public/s/{code}", response_model=ShareResolveResponse)
async def resolve_share(code: str, response: Response, db: AsyncSession = Depends(get_db)) -> ShareResolveResponse:
    link, share_code = await _resolve_link(db, code)
    await db.execute(update(ShareLink).where(ShareLink.id == link.id).values(open_count=ShareLink.open_count + 1))
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return ShareResolveResponse(target_type=link.target_type, share_code=share_code, target_url=_target_url(link.target_type, share_code))


# --- Public pages ------------------------------------------------------------------------------

@router.get("/public/opportunities/{share_code}")
async def public_opportunity(share_code: str, response: Response, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> dict:
    item, org = await _public_opportunity(db, share_code=share_code)
    if user:
        # A shared link is always viewable; this only records the view (source "share").
        await admit(db, user, [item.id], "share")
        await db.commit()
        response.headers["Cache-Control"] = "private, no-store"
    else:
        response.headers["Cache-Control"] = "public, max-age=60"
    body = opportunity_payload(item).model_dump(mode="json")
    body.update({"fit_score": None, "fit_reason": None, "is_locked": False, "share_code": item.share_code})
    org_payload = organisation_payload(org)
    body["organisation"] = org_payload.model_dump(mode="json") if org_payload else None
    return body


@router.get("/public/reels/{share_code}", response_model=ReelResponse)
async def public_reel(share_code: str, response: Response, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> ReelResponse:
    """Reels are for signed-in Runners. Logged out, a shared link is a preview (title, org,
    thumbnail, so link previews still work) without the playable video or its source link."""
    reel = await _public_reel(db, share_code=share_code)
    body = await reel_payload(db, reel)
    if user is None:
        response.headers["Cache-Control"] = "public, max-age=60"
        return body.model_copy(update={"provider_video_id": None, "embed_url": None, "source_url": None, "requires_sign_in": True})
    response.headers["Cache-Control"] = "private, no-store"
    return body


def _absolute(url: str | None) -> str | None:
    if not url:
        return None
    if url.startswith(("https://", "http://")):
        return url
    return f"{_frontend()}/{url.lstrip('/')}"


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@router.get("/public/og/{code}", response_model=OgResponse)
async def og_meta(code: str, response: Response, kind: str = Query(default="share", pattern="^(share|opportunity|reel)$"), db: AsyncSession = Depends(get_db)) -> OgResponse:
    """Link-preview metadata for the Vercel crawler functions. Does not count share opens."""
    if kind == "share":
        link, _ = await _resolve_link(db, code)
        target_type, target_id = link.target_type, link.target_id
    else:
        target_type, target_id = kind, None
    if target_type == "opportunity":
        item, org = await (_public_opportunity(db, opportunity_id=target_id) if target_id else _public_opportunity(db, share_code=code))
        media = next((entry.get("url") or entry.get("poster") for entry in (item.fit_metadata or {}).get("media") or [] if isinstance(entry, dict) and str(entry.get("type") or entry.get("media_type") or "image").startswith("image") and (entry.get("url") or entry.get("poster"))), None)
        image = _absolute(media) or public_url(org.banner_key if org else None) or public_url(org.logo_key if org else None)
        parts = [f"From {org.name}{' (Verified Source)' if org.verified else ''}." if org else None, f"Deadline {item.deadline:%d %b %Y}." if item.deadline else None, item.summary]
        title, description, share_code = item.title, _clip(" ".join(part for part in parts if part), 280), item.share_code
    else:
        reel = await (_public_reel(db, reel_id=target_id) if target_id else _public_reel(db, share_code=code))
        org = await db.get(Organisation, reel.organisation_id) if reel.organisation_id else None
        image = reel.thumbnail_url
        lead = f"A reel from {org.name} on Twual." if org else "A reel on Twual."
        title, description, share_code = reel.title, _clip(f"{lead} {reel.caption or ''}", 280), reel.share_code
    url = _target_url(target_type, share_code)
    response.headers["Cache-Control"] = "public, max-age=300"
    return OgResponse(title=_clip(title, 120), description=description, image=_absolute(image) or _absolute(DEFAULT_OG_IMAGE) or "", url=url, target_type=target_type, share_code=share_code, target_url=url)


@router.get("/public/site-metrics", response_model=SiteMetricsResponse)
async def public_site_metrics(response: Response, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)) -> SiteMetricsResponse:
    data = await site_metrics(db)
    if data["lines"] and is_stale(data["fetched_at"]):
        background_tasks.add_task(refresh_if_due)  # serve now, refresh for the next visitor
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
    return SiteMetricsResponse(**data)


# --- Public organisation profile ------------------------------------------------------------------
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,119}$")
PUBLIC_ORG_FIELDS = (
    "id", "slug", "name", "organisation_type", "description", "website", "country", "contact_email",
    "socials", "logo_url", "banner_url", "verified", "verification_tier", "status", "verified_at", "created_at",
)


def _org_opportunities(org: Organisation):
    from datetime import datetime, timezone

    from sqlalchemy import or_

    from ..models import OpportunitySubmission

    now = datetime.now(timezone.utc)
    submitted = select(OpportunitySubmission.opportunity_id).where(OpportunitySubmission.organisation_id == org.id)
    return (
        select(Opportunity)
        .where(Opportunity.status == OpportunityStatus.PUBLISHED)
        .where(or_(Opportunity.organisation_id == org.id, Opportunity.id.in_(submitted)))
        .where(or_(Opportunity.deadline.is_(None), Opportunity.deadline > now))
        .order_by(Opportunity.deadline.is_(None), Opportunity.deadline, Opportunity.created_at.desc(), Opportunity.id)
    )


def _org_card(item: Opportunity) -> dict:
    # Teaser cards only: the full listing (and its share code) costs a quota view in the app.
    return {
        "id": item.id, "title": item.title, "category": item.category, "location": item.location,
        "deadline": item.deadline.isoformat() if item.deadline else None,
        "summary": _clip(item.summary or "", 160), "locked": True,
    }


async def _public_org(db: AsyncSession, slug: str) -> Organisation:
    if not SLUG.match(slug):
        raise _not_found("Organisation not found")
    org = await db.scalar(select(Organisation).where(Organisation.slug == slug))
    if not org or org.status != "active":
        raise _not_found("Organisation not found")
    return org


@router.get("/public/orgs/{slug}/opportunities")
async def public_org_opportunities(slug: str, response: Response, page: PageParams = Depends(), db: AsyncSession = Depends(get_db)) -> dict:
    """The next 20 of an organisation's open opportunities, as teaser cards."""
    org = await _public_org(db, slug)
    rows, next_offset, total = await paginate(db, _org_opportunities(org), page)
    response.headers["Cache-Control"] = "public, max-age=120"
    return {"items": [_org_card(item) for item in rows], "next_offset": next_offset, "total": total}


@router.get("/public/orgs/{slug}")
async def public_org_profile(slug: str, response: Response, db: AsyncSession = Depends(get_db)) -> dict:
    """Logged-out organisation profile: public fields, open opportunities and published reels.

    Pending, rejected and suspended organisations are not public (404), so an org only gets a
    public page once Trustcore has accepted it.
    """


    from ..orgs import org_payload
    from ..reels import build_reel_payloads

    org = await _public_org(db, slug)
    rows, next_offset, total = await paginate(db, _org_opportunities(org), PageParams(offset=0, limit=MAX_PAGE))
    reels = (await db.scalars(
        visible_reels_query().where(Reel.organisation_id == org.id).order_by(Reel.published_at.desc()).limit(30)
    )).all()
    body = {key: value for key, value in org_payload(org).items() if key in PUBLIC_ORG_FIELDS}
    # Teaser cards only: the full listing (and its share code) costs a quota view in the app.
    body["opportunities"] = [_org_card(item) for item in rows]
    body["opportunities_next_offset"] = next_offset
    body["opportunities_total"] = total
    body["reels"] = [reel.model_dump(mode="json") for reel in await build_reel_payloads(db, list(reels))]
    response.headers["Cache-Control"] = "public, max-age=120"
    return body
