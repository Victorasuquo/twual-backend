"""The Runner's own profile card: photo, name, bio and a summary of their activity on Twual."""

from __future__ import annotations

import hashlib

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import taxonomy
from ..accounts import avatar_for, education_label, stage_label
from ..billing import active_pro_entitlement
from ..db import get_db
from ..dependencies import current_user
from ..images import ImageRejected, process_image
from ..malware import scan_upload
from ..models import Lock, Move, OpportunityView, RunnerProfile, User, WatchSession
from ..storage import store_public_object

router = APIRouter()
ACTIVE_MOVES = ("planned", "started", "in_progress")


class ProfileCardUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=160)
    bio: str | None = Field(default=None, max_length=280)

    @field_validator("full_name", "bio")
    @classmethod
    def _tidy(cls, value: str | None) -> str | None:
        return " ".join(value.split()) if value is not None else None


async def card_payload(db: AsyncSession, user: User) -> dict:
    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
    moves = dict((await db.execute(select(Move.status, func.count()).where(Move.user_id == user.id).group_by(Move.status))).all())
    locks = await db.scalar(select(func.count()).select_from(Lock).where(Lock.user_id == user.id)) or 0
    seen = await db.scalar(select(func.count(func.distinct(OpportunityView.opportunity_id))).where(OpportunityView.user_id == user.id)) or 0
    reels, seconds = (await db.execute(select(func.count(func.distinct(WatchSession.reel_id)), func.coalesce(func.sum(WatchSession.seconds_watched), 0)).where(WatchSession.user_id == user.id))).one()
    pro = await active_pro_entitlement(db, user.id)
    constraints = (profile.constraints if profile else None) or {}
    return {
        "full_name": user.full_name,
        "email": user.email,
        "bio": user.bio,
        "avatar_url": avatar_for(user),
        "has_uploaded_avatar": bool(user.avatar_key),
        "member_since": user.created_at,
        "plan": "pro" if pro else "free",
        "pro_until": pro.expires_at if pro else None,
        "email_verified": bool(user.email_verified),
        "nationality": profile.nationality if profile else None,
        "location": profile.location if profile else None,
        "career_stage": stage_label(profile.career_stage) if profile else None,
        "education_level": education_label(constraints.get("education_level")),
        "interests": [taxonomy.interest_label(slug) for slug in (profile.interests or [])] if profile else [],
        "skills": list(profile.skills or []) if profile else [],
        "completion_percent": (profile.completion_percent or 0) if profile else 0,
        "stats": {
            "locked": int(locks),
            "active_applications": int(sum(moves.get(status, 0) for status in ACTIVE_MOVES)),
            "submitted": int(moves.get("submitted", 0)),
            "landed": int(moves.get("landed", 0)),
            "opportunities_seen": int(seen),
            "reels_watched": int(reels or 0),
            "watch_minutes": round(float(seconds or 0) / 60),
        },
    }


@router.get("/me/profile-card")
async def get_profile_card(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await card_payload(db, user)


@router.patch("/me/profile-card")
async def update_profile_card(payload: ProfileCardUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    data = payload.model_dump(exclude_unset=True)
    if data.get("full_name"):
        user.full_name = data["full_name"]
    if "bio" in data:
        user.bio = data["bio"] or None
    await db.commit()
    await db.refresh(user)
    return await card_payload(db, user)


@router.post("/me/avatar")
async def upload_avatar(file: UploadFile = File(...), user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    content = await file.read(5 * 1024 * 1024 + 1)
    try:
        image = process_image(content, "avatar")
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
    key = f"avatars/{user.id}/{digest}.{image.extension}"
    try:
        await store_public_object(key, image.content, image.content_type)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Image storage is temporarily unavailable") from exc
    user.avatar_key = key
    await db.commit()
    await db.refresh(user)
    return await card_payload(db, user)


@router.delete("/me/avatar")
async def remove_avatar(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> dict:
    user.avatar_key = None
    await db.commit()
    await db.refresh(user)
    return await card_payload(db, user)
