"""Reel intake, optional auth and the shared reel payload (workstream D).

Reels are third-party videos (YouTube, Instagram) that a Source or an admin links to Twual.
YouTube plays inside the IFrame Player API with minimal chrome; Instagram cannot be embedded
with playback control, so the client renders a poster card that opens Instagram and records
the tap through `POST /reels/{id}/open-external`.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_db
from .dependencies import bearer, current_user
from .models import (
    Opportunity,
    OpportunityStatus,
    OpportunitySubmission,
    Organisation,
    Reel,
    User,
    WatchSession,
)
from .schemas import ReelOpportunity, ReelOrganisation, ReelResponse, ReelStats
from .security import decode_access_token
from .storage import public_url

logger = logging.getLogger("twual.reels")

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"}
YOUTUBE_SHORT_HOSTS = {"youtu.be", "www.youtu.be"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
INSTAGRAM_ID = re.compile(r"^[A-Za-z0-9_-]{5,40}$")
ANON_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
OEMBED_TIMEOUT_SECONDS = httpx.Timeout(8.0, connect=5.0)
WATCHING_NOW_SECONDS = 30
EXTERNAL_OPEN_DEVICE = "external:instagram"
# Tests inject an httpx.MockTransport here; production leaves it None.
oembed_transport: httpx.AsyncBaseTransport | None = None


@dataclass(frozen=True)
class ParsedVideo:
    provider: str  # youtube|instagram
    video_id: str
    is_short: bool = False

    @property
    def canonical_url(self) -> str:
        if self.provider == "youtube":
            return f"https://www.youtube.com/shorts/{self.video_id}" if self.is_short else f"https://www.youtube.com/watch?v={self.video_id}"
        return f"https://www.instagram.com/reel/{self.video_id}/"


def parse_video_url(url: str) -> ParsedVideo:
    """Accept YouTube and Instagram reel links only. Raises ValueError for anything else."""
    raw = (url or "").strip()
    if not raw or len(raw) > 800 or any(ch.isspace() for ch in raw):
        raise ValueError("Enter a YouTube or Instagram link")
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("Enter a YouTube or Instagram link")
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]
    if host in YOUTUBE_SHORT_HOSTS:
        video_id = parts[0] if parts else ""
        if YOUTUBE_ID.match(video_id):
            return ParsedVideo("youtube", video_id)
        raise ValueError("That YouTube link has no valid video id")
    if host in YOUTUBE_HOSTS:
        if parts[:1] == ["watch"] and len(parts) == 1:
            video_id = (parse_qs(parsed.query).get("v") or [""])[0]
            if YOUTUBE_ID.match(video_id):
                return ParsedVideo("youtube", video_id)
        elif len(parts) >= 2 and parts[0] in {"shorts", "embed", "live", "v"}:
            if YOUTUBE_ID.match(parts[1]):
                return ParsedVideo("youtube", parts[1], is_short=parts[0] == "shorts")
        raise ValueError("That YouTube link has no valid video id")
    if host in INSTAGRAM_HOSTS:
        if len(parts) >= 2 and parts[0] in {"reel", "reels", "p"} and INSTAGRAM_ID.match(parts[1]):
            return ParsedVideo("instagram", parts[1])
        raise ValueError("Use an Instagram reel or post link (instagram.com/reel/...)")
    raise ValueError("Only YouTube and Instagram links are supported")


def embed_url(provider: str, video_id: str) -> str | None:
    if provider == "youtube":
        return f"https://www.youtube-nocookie.com/embed/{video_id}"
    return None


def youtube_fallback_thumbnail(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


@dataclass
class Enrichment:
    title: str | None
    thumbnail_url: str | None
    orientation: str


async def enrich(video: ParsedVideo, *, title: str | None, orientation: str | None, client: httpx.AsyncClient | None = None) -> Enrichment:
    """Fill title, thumbnail and orientation. Never raises because a provider is down."""
    if video.provider == "instagram":
        if not title:
            raise HTTPException(status_code=422, detail="A title is required for Instagram reels")
        return Enrichment(title=title, thumbnail_url=None, orientation=orientation or "portrait")
    fetched_title: str | None = None
    thumbnail: str | None = None
    owned = client is None
    http = client or httpx.AsyncClient(timeout=OEMBED_TIMEOUT_SECONDS, follow_redirects=True, transport=oembed_transport, headers={"User-Agent": "TwualBot/1.0 (+https://twual.com/trust)"})
    try:
        response = await http.get("https://www.youtube.com/oembed", params={"format": "json", "url": video.canonical_url})
        if response.status_code == 200:
            data = response.json()
            fetched_title = str(data.get("title") or "").strip()[:240] or None
            candidate = str(data.get("thumbnail_url") or "")
            thumbnail = candidate if candidate.startswith("https://") else None
        else:
            logger.info("youtube_oembed_status", extra={"status": response.status_code, "video_id": video.video_id})
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("youtube_oembed_failed: %s", exc.__class__.__name__)
    finally:
        if owned:
            await http.aclose()
    final_title = title or fetched_title
    if not final_title:
        raise HTTPException(status_code=422, detail="We could not read this video's title. Add a title and try again.")
    return Enrichment(
        title=final_title,
        thumbnail_url=thumbnail or youtube_fallback_thumbnail(video.video_id),
        orientation=orientation or ("portrait" if video.is_short else "landscape"),
    )


def clean_tags(tags: list[str] | None) -> list[str]:
    result: list[str] = []
    for tag in tags or []:
        value = re.sub(r"\s+", " ", str(tag)).strip().lstrip("#")[:40]
        if value and value.lower() not in {item.lower() for item in result}:
            result.append(value)
    return result[:12]


# --- Optional authentication -------------------------------------------------------------------

async def optional_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer), db: AsyncSession = Depends(get_db)) -> User | None:
    """The signed-in user, or None for no token or an invalid/expired/non-access token.

    Delegates the final lookup to `current_user`, so any account checks added there (token
    version, deactivated accounts) apply here too.
    """
    if not credentials or not credentials.credentials:
        return None
    return await user_from_token(credentials.credentials, db, credentials)


async def user_from_token(token: str, db: AsyncSession, credentials: HTTPAuthorizationCredentials | None = None) -> User | None:
    try:
        payload = decode_access_token(token)
    except (jwt.PyJWTError, ValueError):
        return None
    if payload.get("type") not in (None, "access"):
        return None
    try:
        return await current_user(credentials or HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), db)
    except HTTPException:
        return None


def anon_from_request(request: Request) -> str | None:
    value = (request.headers.get("X-Twual-Anon") or "").strip()
    return value if ANON_ID.match(value) else None


# --- Helpers -----------------------------------------------------------------------------------

def aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def visible_reel_clause():
    """Published reels whose organisation (if any) is not suspended."""
    return and_(Reel.status == "published", or_(Reel.organisation_id.is_(None), Organisation.status.is_(None), Organisation.status != "suspended"))


def visible_reels_query():
    return select(Reel).outerjoin(Organisation, Organisation.id == Reel.organisation_id).where(visible_reel_clause())


async def opportunity_organisation_id(db: AsyncSession, item: Opportunity) -> str | None:
    if item.organisation_id:
        return item.organisation_id
    return await db.scalar(select(OpportunitySubmission.organisation_id).where(OpportunitySubmission.opportunity_id == item.id))


def organisation_payload(org: Organisation | None) -> ReelOrganisation | None:
    if not org:
        return None
    return ReelOrganisation(id=org.id, name=org.name, slug=org.slug, logo_url=public_url(org.logo_key), verified=bool(org.verified))


async def reel_stats(db: AsyncSession, reel_ids: list[str]) -> dict[str, ReelStats]:
    if not reel_ids:
        return {}
    cutoff = utcnow() - timedelta(seconds=WATCHING_NOW_SECONDS)
    live = func.sum(case((and_(WatchSession.ended_at.is_(None), WatchSession.last_heartbeat_at >= cutoff), 1), else_=0))
    rows = await db.execute(select(WatchSession.reel_id, func.count(WatchSession.id), live).where(WatchSession.reel_id.in_(reel_ids)).group_by(WatchSession.reel_id))
    stats = {reel_id: ReelStats() for reel_id in reel_ids}
    for reel_id, views, watching in rows.all():
        stats[reel_id] = ReelStats(views=int(views or 0), watchers_now=int(watching or 0))
    return stats


async def build_reel_payloads(db: AsyncSession, reels: list[Reel], response_cls: type[ReelResponse] = ReelResponse, extra: dict[str, dict] | None = None) -> list[ReelResponse]:
    if not reels:
        return []
    org_ids = {reel.organisation_id for reel in reels if reel.organisation_id}
    opp_ids = {reel.opportunity_id for reel in reels if reel.opportunity_id}
    orgs = {org.id: org for org in (await db.scalars(select(Organisation).where(Organisation.id.in_(org_ids)))).all()} if org_ids else {}
    opps = {opp.id: opp for opp in (await db.scalars(select(Opportunity).where(Opportunity.id.in_(opp_ids)))).all()} if opp_ids else {}
    stats = await reel_stats(db, [reel.id for reel in reels])
    result = []
    for reel in reels:
        opp = opps.get(reel.opportunity_id or "")
        opportunity = ReelOpportunity(id=opp.id, title=opp.title, share_code=opp.share_code, deadline=aware(opp.deadline), category=opp.category) if opp and opp.status == OpportunityStatus.PUBLISHED else None
        result.append(response_cls(
            id=reel.id,
            share_code=reel.share_code,
            provider=reel.provider,
            provider_video_id=reel.provider_video_id,
            embed_url=embed_url(reel.provider, reel.provider_video_id),
            source_url=reel.source_url,
            thumbnail_url=reel.thumbnail_url,
            orientation=reel.orientation,
            title=reel.title,
            caption=reel.caption,
            tags=list(reel.tags or []),
            organisation=organisation_payload(orgs.get(reel.organisation_id or "")),
            opportunity=opportunity,
            stats=stats.get(reel.id, ReelStats()),
            **((extra or {}).get(reel.id, {})),
        ))
    return result


async def reel_payload(db: AsyncSession, reel: Reel) -> ReelResponse:
    return (await build_reel_payloads(db, [reel]))[0]
