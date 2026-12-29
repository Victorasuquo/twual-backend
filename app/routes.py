"""Aggregates the per-area routers under one APIRouter mounted at /api/v1."""
from fastapi import APIRouter

from .routers import (
    admin,
    auth,
    billing,
    collections,
    customers,
    health,
    line,
    me,
    notifications,
    profile_card,
    public,
    reels,
    sources,
)

router = APIRouter()
router.include_router(health.router)
router.include_router(auth.router)
router.include_router(me.router)
router.include_router(profile_card.router)
router.include_router(notifications.router)
router.include_router(line.router)
router.include_router(sources.router)
router.include_router(admin.router)
router.include_router(customers.router)
router.include_router(billing.router)
router.include_router(collections.router)
router.include_router(reels.router)
router.include_router(public.router)
