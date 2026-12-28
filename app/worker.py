import asyncio
import logging
from datetime import datetime, timedelta, timezone

from celery import Celery
from sqlalchemy import select

from .config import get_settings
from .db import SessionLocal
from .ingestion import content_hash, extract_opportunity, fetch_source, persist_raw_snapshot
from .models import (
    IngestionCandidate,
    IngestionSource,
    Lock,
    Notification,
    Opportunity,
    OpportunityStatus,
    User,
)
from .mongo import enforce_snapshot_retention
from .observability import record_task
from .retention import enforce_postgres_retention

logger = logging.getLogger(__name__)

celery_app = Celery("twual", broker=get_settings().redis_url, backend=get_settings().redis_url)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Africa/Lagos",
    beat_schedule={
        "expire-opportunities-hourly": {"task": "app.worker.expire_opportunities", "schedule": 3600},
        "run-ingestion-daily": {"task": "app.worker.run_ingestion", "schedule": 86400},
        "enforce-retention-daily": {"task": "app.worker.enforce_retention", "schedule": 86400},
        "notify-deadlines-daily": {"task": "app.worker.notify_deadlines", "schedule": 86400},
    },
)


@celery_app.task
def expire_opportunities() -> str:
    return asyncio.run(_expire_opportunities())


@celery_app.task
def run_ingestion() -> str:
    return asyncio.run(_run_ingestion())


@celery_app.task
def enforce_retention() -> str:
    return asyncio.run(_enforce_retention())


@celery_app.task
def notify_deadlines() -> str:
    return asyncio.run(_notify_deadlines())


async def _expire_opportunities() -> str:
    try:
        async with SessionLocal() as db:
            result = await db.scalars(select(Opportunity).where(Opportunity.status == OpportunityStatus.PUBLISHED))
            expired = 0
            now = datetime.now(timezone.utc)
            for item in result.all():
                deadline = item.deadline
                if deadline and deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                if deadline and deadline < now:
                    item.status = OpportunityStatus.EXPIRED
                    expired += 1
            await db.commit()
            record_task("expire_opportunities", "success")
            return f"expired {expired} opportunities"
    except Exception:
        record_task("expire_opportunities", "failed")
        raise


async def _run_ingestion() -> str:
    try:
        async with SessionLocal() as db:
            sources = await db.scalars(select(IngestionSource).where(IngestionSource.active.is_(True)))
            created = 0
            for source in sources.all():
                try:
                    body, content_type = await fetch_source(source.source_url)
                    digest = content_hash(body)
                    duplicate = await db.scalar(select(IngestionCandidate).where(IngestionCandidate.content_hash == digest))
                    if duplicate:
                        continue
                    extracted = extract_opportunity(source.source_url, body, content_type)
                    snapshot_ref = await persist_raw_snapshot(source.source_url, body, content_type)
                    db.add(IngestionCandidate(source_id=source.id, source_url=source.source_url, content_hash=digest, title=extracted.title, summary=extracted.summary, category=extracted.category, location=extracted.location, application_url=extracted.application_url, deadline=extracted.deadline, benefits=extracted.benefits, eligibility=extracted.eligibility, extraction=extracted.extraction, confidence=extracted.confidence, raw_snapshot_ref=snapshot_ref))
                    source.last_fetched_at = datetime.now(timezone.utc)
                    created += 1
                except Exception as exc:  # noqa: BLE001 - one bad connector must not stop the daily sweep.
                    logger.warning("Ingestion source %s failed: %s", source.id, exc)
                    continue
            await db.commit()
            record_task("run_ingestion", "success")
            return f"created {created} ingestion candidates"
    except Exception:
        record_task("run_ingestion", "failed")
        raise


async def _enforce_retention() -> str:
    try:
        postgres = await enforce_postgres_retention()
        mongo = 0
        if get_settings().mongodb_url:
            mongo = await enforce_snapshot_retention(get_settings().retention_snapshot_days)
        record_task("enforce_retention", "success")
        return f"deleted {postgres['action_tokens']} action tokens, {postgres['email_deliveries']} emails, {mongo} snapshots"
    except Exception:
        record_task("enforce_retention", "failed")
        raise


async def _notify_deadlines() -> str:
    try:
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=7)
        created = 0
        async with SessionLocal() as db:
            rows = await db.execute(
                select(Lock, Opportunity, User)
                .join(Opportunity, Opportunity.id == Lock.opportunity_id)
                .join(User, User.id == Lock.user_id)
                .where(Opportunity.status == OpportunityStatus.PUBLISHED, Opportunity.deadline.is_not(None), Opportunity.deadline >= now, Opportunity.deadline <= horizon)
            )
            for lock, opportunity, user in rows.all():
                deadline = opportunity.deadline
                if deadline and deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                days = max(1, (deadline - now).days) if deadline else 1
                dedupe_key = f"deadline:{user.id}:{opportunity.id}:{deadline.date() if deadline else 'unknown'}"
                if await db.scalar(select(Notification.id).where(Notification.dedupe_key == dedupe_key)):
                    continue
                db.add(Notification(user_id=user.id, notification_type="deadline_reminder", title="Your Lock is closing soon", body=f"{opportunity.title} closes in about {days} day(s).", data={"opportunity_id": opportunity.id, "deadline": deadline.isoformat() if deadline else None}, dedupe_key=dedupe_key))
                created += 1
            await db.commit()
        record_task("notify_deadlines", "success")
        return f"created {created} deadline notifications"
    except Exception:
        record_task("notify_deadlines", "failed")
        raise
