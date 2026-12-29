"""Curated collections (buckets and weekly top picks): public read plus shared payload helpers.

Public reads respect the free daily quota without spending it: Pro users get full items, free
users get full items only for opportunities they already opened today, and everything else (all
items for anonymous visitors) comes back with ``locked: true`` and teaser fields only. Opening an
item goes through the Line detail endpoint, which is where quota.admit() records the view.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..dependencies import bearer, current_user
from ..models import (
    Collection,
    CollectionItem,
    Opportunity,
    OpportunityStatus,
    OpportunityView,
    User,
)
from ..quota import is_pro, lagos_today
from .common import is_expired, opportunity_payload

router = APIRouter()

TEASER_SUMMARY_CHARS = 160


async def optional_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer), db: AsyncSession = Depends(get_db)) -> User | None:
    if not credentials:
        return None
    try:
        return await current_user(credentials, db)
    except HTTPException:
        return None


async def collection_opportunities(db: AsyncSession, collection_id: str, *, public: bool) -> list[Opportunity]:
    rows = await db.execute(select(Opportunity).join(CollectionItem, CollectionItem.opportunity_id == Opportunity.id).where(CollectionItem.collection_id == collection_id).order_by(CollectionItem.position.asc()))
    items = list(rows.scalars().all())
    if public:
        items = [item for item in items if item.status == OpportunityStatus.PUBLISHED and not (item.deadline and is_expired(item.deadline))]
    return items


def full_item(item: Opportunity) -> dict:
    return {**opportunity_payload(item).model_dump(mode="json"), "locked": False}


def teaser_item(item: Opportunity) -> dict:
    payload = opportunity_payload(item).model_dump(mode="json")
    summary = payload.get("summary") or ""
    payload.update({
        "summary": summary if len(summary) <= TEASER_SUMMARY_CHARS else summary[:TEASER_SUMMARY_CHARS].rsplit(" ", 1)[0] + "…",
        "application_url": None, "source_url": None, "eligibility": {}, "benefits": [],
        "required_documents": [], "application_steps": [], "matched_factors": [], "missing_requirements": [],
        "share_code": None, "locked": True,
    })
    return payload


def collection_payload(collection: Collection, items: list[dict]) -> dict:
    return {"id": collection.id, "slug": collection.slug, "title": collection.title, "description": collection.description, "kind": collection.kind, "published": collection.published, "starts_at": collection.starts_at, "ends_at": collection.ends_at, "items": items}


def _in_window(collection: Collection, now: datetime) -> bool:
    starts = collection.starts_at.replace(tzinfo=timezone.utc) if collection.starts_at and collection.starts_at.tzinfo is None else collection.starts_at
    ends = collection.ends_at.replace(tzinfo=timezone.utc) if collection.ends_at and collection.ends_at.tzinfo is None else collection.ends_at
    return (not starts or starts <= now) and (not ends or ends > now)


async def _public_items(db: AsyncSession, items: list[Opportunity], user: User | None) -> list[dict]:
    if not items:
        return []
    if not user:
        admitted: set[str] = set()
    elif await is_pro(db, user):
        admitted = {item.id for item in items}
    else:
        rows = await db.scalars(select(OpportunityView.opportunity_id).where(OpportunityView.user_id == user.id, OpportunityView.view_date == lagos_today(), OpportunityView.opportunity_id.in_([item.id for item in items])))
        admitted = set(rows.all())
    return [full_item(item) if item.id in admitted else teaser_item(item) for item in items]


@router.get("/collections")
async def public_collections(kind: str | None = Query(default=None, pattern="^(bucket|weekly_top)$"), user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    query = select(Collection).where(Collection.published.is_(True)).order_by(Collection.created_at.desc())
    if kind:
        query = query.where(Collection.kind == kind)
    now = datetime.now(timezone.utc)
    collections = [item for item in (await db.scalars(query)).all() if _in_window(item, now)]
    result = []
    for collection in collections[:50]:
        items = await collection_opportunities(db, collection.id, public=True)
        result.append(collection_payload(collection, await _public_items(db, items, user)))
    return result


@router.get("/collections/{slug}")
async def public_collection(slug: str, user: User | None = Depends(optional_user), db: AsyncSession = Depends(get_db)) -> dict:
    collection = await db.scalar(select(Collection).where(Collection.slug == slug, Collection.published.is_(True)))
    if not collection or not _in_window(collection, datetime.now(timezone.utc)):
        raise HTTPException(status_code=404, detail="Collection not found")
    items = await collection_opportunities(db, collection.id, public=True)
    return collection_payload(collection, await _public_items(db, items, user))
