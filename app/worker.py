"""Celery worker and beat schedule (Africa/Lagos).

Every task is a sync wrapper that runs its coroutine through `task_db.run_task`, which gives the
coroutine a fresh event loop, a NullPool engine that is disposed afterwards, and fresh Mongo and
Redis clients. The async job functions take the sessionmaker as an argument so tests can run them
against the app's own database. Jobs that touch many users commit per user: one bad user is
logged and counted, and the task then reports failure instead of a false "success".
"""

from __future__ import annotations

import logging
import ssl
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from celery import Celery
from celery.schedules import crontab
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .ingestion import content_hash, extract_opportunity, fetch_source, persist_raw_snapshot
from .models import (
    Collection,
    CollectionItem,
    EmailDelivery,
    EmailPreference,
    IngestionCandidate,
    IngestionSource,
    Lock,
    Move,
    Opportunity,
    OpportunityStatus,
    OpportunityView,
    Organisation,
    RunnerProfile,
    User,
)
from .mongo import enforce_snapshot_retention
from .notify import MAX_DELIVERY_RETRIES, deliver_payload, notify, send_template
from .observability import record_task
from .providers import ResendError
from .retention import enforce_postgres_retention
from .services import calculate_fit
from .task_db import SessionFactory, run_task

logger = logging.getLogger(__name__)
LAGOS = ZoneInfo("Africa/Lagos")

# MoveRequest allows planned|started|submitted|landed|withdrawn; "started" is the only
# in-progress status today. "in_progress" is listed so a future status is picked up too.
IN_PROGRESS_MOVE_STATUSES = ("started", "in_progress")
DEADLINE_BUCKETS = ((1, 0, 1), (7, 2, 7))  # (bucket, min days left, max days left)
APPLICATION_BUCKETS = ((3, 3, 6), (7, 7, 13))  # (bucket, min days stale, max days stale)
DIGEST_SIZE = 5

celery_app = Celery("twual", broker=get_settings().redis_url, backend=get_settings().redis_url)
if get_settings().redis_url.startswith("rediss://"):
    # TLS Redis (Upstash, ElastiCache): Celery refuses rediss:// unless certificate checking is stated.
    celery_app.conf.broker_use_ssl = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
    celery_app.conf.redis_backend_use_ssl = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Africa/Lagos",
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "expire-opportunities-hourly": {"task": "app.worker.expire_opportunities", "schedule": crontab(minute=5)},
        "enforce-retention-daily": {"task": "app.worker.enforce_retention", "schedule": crontab(hour=2, minute=0)},
        "refresh-site-metrics": {"task": "app.worker.refresh_site_metrics", "schedule": crontab(minute="*/30")},
        "reprocess-billing-events": {"task": "app.worker.reprocess_billing_events", "schedule": crontab(minute="*/10")},
        "run-ingestion-daily": {"task": "app.worker.run_ingestion", "schedule": crontab(hour=4, minute=0)},
        "weekly-digest-monday": {"task": "app.worker.send_weekly_digest", "schedule": crontab(hour=7, minute=0, day_of_week="mon")},
        "quota-reset-nudge-daily": {"task": "app.worker.send_quota_reset_nudges", "schedule": crontab(hour=7, minute=30)},
        "deadline-reminders-daily": {"task": "app.worker.notify_deadlines", "schedule": crontab(hour=8, minute=0)},
        "application-reminders-daily": {"task": "app.worker.notify_applications", "schedule": crontab(hour=18, minute=0)},
        "tracker-reminders-hourly": {"task": "app.worker.send_tracker_reminders", "schedule": crontab(minute=0)},
    },
)


class TaskFailures(RuntimeError):
    """Raised after a job finished but some users or items failed, so Celery records a failure."""


def _run(name: str, job: Callable[[SessionFactory], Awaitable[str]]) -> str:
    try:
        result = run_task(job)
    except Exception:
        record_task(name, "failed")
        logger.exception("Task %s failed", name)
        raise
    record_task(name, "success")
    return result


def _finish(name: str, summary: str, failures: int) -> str:
    if failures:
        raise TaskFailures(f"{name}: {summary}; {failures} failed")
    return summary


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _now(now: datetime | None) -> datetime:
    return _aware(now) if now else datetime.now(timezone.utc)


def _frontend(path: str) -> str:
    return get_settings().frontend_url.rstrip("/") + path


def _opportunity_path(opportunity: Opportunity) -> str:
    return f"/o/{opportunity.share_code}" if opportunity.share_code else "/app"


def _open_opportunity_filter(now: datetime) -> Any:
    return (Opportunity.status == OpportunityStatus.PUBLISHED) & or_(Opportunity.deadline.is_(None), Opportunity.deadline > now)


async def _emailable(db: AsyncSession, user: User) -> bool:
    """Scheduled emails go only to live accounts with a confirmed address."""
    return user.deleted_at is None and bool(user.email_verified)


async def _users_with(db: AsyncSession, category: str) -> list[User]:
    """Live users whose `category` preference is on (no preference row means on)."""
    column = getattr(EmailPreference, category)
    rows = await db.scalars(
        select(User).outerjoin(EmailPreference, EmailPreference.user_id == User.id)
        .where(User.deleted_at.is_(None), or_(EmailPreference.id.is_(None), column.is_(True), column.is_(None)))
        .order_by(User.created_at)
    )
    return list(rows.all())


# ---------------------------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------------------------

@celery_app.task(name="app.worker.expire_opportunities")
def expire_opportunities() -> str:
    return _run("expire_opportunities", _expire_opportunities)


@celery_app.task(name="app.worker.run_ingestion")
def run_ingestion() -> str:
    return _run("run_ingestion", _run_ingestion)


@celery_app.task(name="app.worker.enforce_retention")
def enforce_retention() -> str:
    return _run("enforce_retention", _enforce_retention)


@celery_app.task(name="app.worker.refresh_site_metrics")
def refresh_site_metrics() -> str:
    return _run("refresh_site_metrics", _refresh_site_metrics)


@celery_app.task(name="app.worker.reprocess_billing_events")
def reprocess_billing_events() -> str:
    return _run("reprocess_billing_events", _reprocess_billing_events)


@celery_app.task(name="app.worker.notify_deadlines")
def notify_deadlines() -> str:
    return _run("notify_deadlines", _notify_deadlines)


@celery_app.task(name="app.worker.notify_applications")
def notify_applications() -> str:
    return _run("notify_applications", _notify_applications)


@celery_app.task(name="app.worker.send_tracker_reminders")
def send_tracker_reminders() -> str:
    return _run("send_tracker_reminders", _send_tracker_reminders)


@celery_app.task(name="app.worker.send_weekly_digest")
def send_weekly_digest() -> str:
    return _run("send_weekly_digest", _send_weekly_digest)


@celery_app.task(name="app.worker.send_quota_reset_nudges")
def send_quota_reset_nudges() -> str:
    return _run("send_quota_reset_nudges", _send_quota_reset_nudges)


@celery_app.task(name="app.worker.deliver_email", bind=True, max_retries=MAX_DELIVERY_RETRIES, acks_late=True)
def deliver_email(self: Any, delivery_id: str, payload: dict[str, Any]) -> str:
    """Retry one email that failed with a retryable error. Backoff: 1, 2, 4, 8, 16 minutes."""
    final = self.request.retries >= MAX_DELIVERY_RETRIES
    try:
        outcome = run_task(lambda sessions: _deliver_email(sessions, delivery_id, payload, final=final))
    except Exception:
        record_task("deliver_email", "failed")
        raise
    if outcome == "retry":
        record_task("deliver_email", "retry")
        raise self.retry(countdown=60 * 2 ** self.request.retries)
    record_task("deliver_email", "success" if outcome == "sent" else "failed")
    if outcome != "sent":
        raise RuntimeError(f"Email {delivery_id} failed: {outcome}")
    return f"email {delivery_id} sent"


# ---------------------------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------------------------

async def _deliver_email(sessions: SessionFactory, delivery_id: str, payload: dict[str, Any], *, final: bool) -> str:
    async with sessions() as db:
        delivery = await db.scalar(select(EmailDelivery).where(EmailDelivery.id == delivery_id))
        if delivery and delivery.status == "sent":
            return "sent"
        try:
            message_id, status = await deliver_payload(payload)
        except ResendError as exc:
            outcome = "retry" if exc.retryable and not final else "failed"
            if delivery:
                delivery.status, delivery.error = ("retrying" if outcome == "retry" else "failed"), str(exc)[:1000]
                await db.commit()
            return outcome
        if delivery:
            delivery.status, delivery.provider_message_id, delivery.error = status, message_id, None
            await db.commit()
        return "sent" if status == "sent" else status


async def _expire_opportunities(sessions: SessionFactory, now: datetime | None = None) -> str:
    moment = _now(now)
    async with sessions() as db:
        result = await db.execute(
            update(Opportunity)
            .where(Opportunity.status == OpportunityStatus.PUBLISHED, Opportunity.deadline.is_not(None), Opportunity.deadline < moment)
            .values(status=OpportunityStatus.EXPIRED)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    return f"expired {result.rowcount or 0} opportunities"


async def _run_ingestion(sessions: SessionFactory) -> str:
    created = failures = 0
    async with sessions() as db:
        sources = (await db.scalars(select(IngestionSource).where(IngestionSource.active.is_(True)))).all()
        for source in sources:
            try:
                body, content_type = await fetch_source(source.source_url)
                digest = content_hash(body)
                if await db.scalar(select(IngestionCandidate.id).where(IngestionCandidate.content_hash == digest)):
                    continue
                extracted = extract_opportunity(source.source_url, body, content_type)
                snapshot_ref = await persist_raw_snapshot(source.source_url, body, content_type)
                db.add(IngestionCandidate(source_id=source.id, source_url=source.source_url, content_hash=digest, title=extracted.title, summary=extracted.summary, category=extracted.category, location=extracted.location, application_url=extracted.application_url, deadline=extracted.deadline, benefits=extracted.benefits, eligibility=extracted.eligibility, extraction=extracted.extraction, confidence=extracted.confidence, raw_snapshot_ref=snapshot_ref))
                source.last_fetched_at = datetime.now(timezone.utc)
                await db.commit()
                created += 1
            except Exception as exc:  # noqa: BLE001 - one bad connector must not stop the sweep.
                await db.rollback()
                failures += 1
                logger.warning("Ingestion source %s failed: %s", source.id, exc)
    return _finish("run_ingestion", f"created {created} ingestion candidates", failures)


async def _enforce_retention(sessions: SessionFactory) -> str:
    postgres = await enforce_postgres_retention(sessions)
    mongo = 0
    if get_settings().mongodb_url:
        mongo = await enforce_snapshot_retention(get_settings().retention_snapshot_days)
    return f"deleted {postgres['action_tokens']} action tokens, {postgres['email_deliveries']} emails, {mongo} snapshots"


async def _refresh_site_metrics(sessions: SessionFactory) -> str:
    try:
        from .site_metrics import refresh_site_metrics as refresh  # workstream D
    except ImportError:
        logger.info("app.site_metrics is not available yet; skipping site metrics refresh")
        return "skipped: app.site_metrics not available"
    async with sessions() as db:
        result = await refresh(db)
        await db.commit()
    return f"site metrics refreshed: {result}"


async def _reprocess_billing_events(sessions: SessionFactory) -> str:
    """Retry Paystack and Flutterwave webhook events whose processing failed, never ran, or
    is waiting on a charge that was not final yet."""
    from .billing import reprocess_unprocessed_events

    async with sessions() as db:
        result = await reprocess_unprocessed_events(db)
        await db.commit()
    summary = f"billing events reprocessed: {result['processed']} processed, {result['failed']} failed, {result.get('pending', 0)} still pending"
    return _finish("reprocess_billing_events", summary, result["failed"])


async def _notify_deadlines(sessions: SessionFactory, now: datetime | None = None) -> str:
    """Locked items closing within 7 days (bucket 7) and 1 day (bucket 1). One email per user."""
    moment = _now(now)
    today = moment.astimezone(LAGOS).date()
    horizon = moment + timedelta(days=8)
    notified = emails = failures = 0
    async with sessions() as db:
        rows = (await db.execute(
            select(Lock.user_id, Opportunity)
            .join(Opportunity, Opportunity.id == Lock.opportunity_id)
            .where(Opportunity.status == OpportunityStatus.PUBLISHED, Opportunity.deadline.is_not(None), Opportunity.deadline > moment, Opportunity.deadline <= horizon)
            .order_by(Opportunity.deadline)
        )).all()
        by_user: dict[str, list[Opportunity]] = defaultdict(list)
        for user_id, opportunity in rows:
            by_user[user_id].append(opportunity)
        for user_id, opportunities in by_user.items():
            try:
                user = await db.scalar(select(User).where(User.id == user_id, User.deleted_at.is_(None)))
                if not user:
                    continue
                fresh: list[dict[str, Any]] = []
                for opportunity in opportunities:
                    deadline = _aware(opportunity.deadline)
                    days_left = (deadline.astimezone(LAGOS).date() - today).days
                    bucket = next((b for b, low, high in DEADLINE_BUCKETS if low <= days_left <= high), None)
                    if bucket is None:
                        continue
                    when = "today" if days_left <= 0 else "tomorrow" if days_left == 1 else f"in {days_left} days"
                    path = _opportunity_path(opportunity)
                    created = await notify(
                        db, user, "deadline_reminder", "Your Lock is closing soon", f"{opportunity.title} closes {when}.",
                        dedupe_key=f"deadline:{user.id}:{opportunity.id}:{bucket}",
                        data={"opportunity_id": opportunity.id, "share_code": opportunity.share_code, "link": path, "deadline": deadline.isoformat(), "bucket": bucket},
                        category="deadline_reminders",
                    )
                    if created:
                        notified += 1
                        fresh.append({"title": opportunity.title, "deadline": deadline, "link": _frontend(path)})
                if fresh and await _emailable(db, user):
                    await send_template(db, user.email, "deadline_reminder", {"name": user.full_name, "items": fresh, "link": _frontend("/app")}, user=user, category="deadline_reminders")
                    emails += 1
                await db.commit()
            except Exception:
                await db.rollback()
                failures += 1
                logger.exception("Deadline reminders failed for user %s", user_id)
    return _finish("notify_deadlines", f"created {notified} deadline notifications, {emails} emails", failures)


async def _notify_applications(sessions: SessionFactory, now: datetime | None = None) -> str:
    """Moves still in progress 3 days (bucket 3) and 7 days (bucket 7) after their last update."""
    moment = _now(now)
    oldest = moment - timedelta(days=max(high for _, _, high in APPLICATION_BUCKETS) + 1)
    newest = moment - timedelta(days=min(low for _, low, _ in APPLICATION_BUCKETS))
    notified = failures = 0
    async with sessions() as db:
        rows = (await db.execute(
            select(Move, Opportunity, User)
            .join(Opportunity, Opportunity.id == Move.opportunity_id)
            .join(User, User.id == Move.user_id)
            .where(Move.status.in_(IN_PROGRESS_MOVE_STATUSES), Move.updated_at <= newest, Move.updated_at > oldest, User.deleted_at.is_(None), _open_opportunity_filter(moment))
        )).all()
        for move, opportunity, user in rows:
            try:
                stale_days = (moment - _aware(move.updated_at)).days
                bucket = next((b for b, low, high in APPLICATION_BUCKETS if low <= stale_days <= high), None)
                if bucket is None:
                    continue
                path = _opportunity_path(opportunity)
                created = await notify(
                    db, user, "application_reminder", "Finish your application", f"You started {opportunity.title} {bucket} days ago. Pick up where you left off.",
                    dedupe_key=f"application:{move.id}:{bucket}:{_aware(move.updated_at).date().isoformat()}",
                    data={"opportunity_id": opportunity.id, "move_id": move.id, "share_code": opportunity.share_code, "link": path, "bucket": bucket},
                    email_template="application_reminder" if await _emailable(db, user) else None,
                    email_context={"name": user.full_name, "title": opportunity.title, "days": bucket, "link": _frontend(path)},
                    category="deadline_reminders",
                )
                notified += 1 if created else 0
                await db.commit()
            except Exception:
                await db.rollback()
                failures += 1
                logger.exception("Application reminder failed for move %s", move.id)
    return _finish("notify_applications", f"created {notified} application reminders", failures)


async def _send_tracker_reminders(sessions: SessionFactory, now: datetime | None = None) -> str:
    """Runner-set tracker reminders that are due: one in-app notification + email each, sent once."""
    moment = _now(now)
    notified = failures = 0
    async with sessions() as db:
        rows = (await db.execute(
            select(Move, Opportunity, User)
            .join(Opportunity, Opportunity.id == Move.opportunity_id)
            .join(User, User.id == Move.user_id)
            .where(Move.remind_at.is_not(None), Move.remind_at <= moment, Move.reminder_sent_at.is_(None), Move.status.not_in(("landed", "withdrawn")), User.deleted_at.is_(None))
            .order_by(Move.remind_at)
            .limit(5000)
        )).all()
        for move, opportunity, user in rows:
            try:
                remind_at = _aware(move.remind_at)
                deadline = _aware(opportunity.deadline)
                path = f"/app/tracker?open={opportunity.id}"
                body = f"You asked us to remind you about {opportunity.title}."
                if deadline and deadline > moment:
                    left = (deadline.astimezone(LAGOS).date() - moment.astimezone(LAGOS).date()).days
                    body += " It closes today." if left <= 0 else " It closes tomorrow." if left == 1 else f" It closes in {left} days."
                created = await notify(
                    db, user, "tracker_reminder", f"Reminder: {opportunity.title}", body,
                    dedupe_key=f"tracker:{move.id}:{remind_at.isoformat()}",
                    data={"opportunity_id": opportunity.id, "move_id": move.id, "share_code": opportunity.share_code, "link": path, "status": move.status},
                    email_template="tracker_reminder" if await _emailable(db, user) else None,
                    email_context={"name": user.full_name, "title": opportunity.title, "deadline": deadline, "status": move.status, "link": _frontend(path)},
                    category="deadline_reminders",
                )
                move.reminder_sent_at = moment
                notified += 1 if created else 0
                await db.commit()
            except Exception:
                await db.rollback()
                failures += 1
                logger.exception("Tracker reminder failed for move %s", move.id)
    return _finish("send_tracker_reminders", f"sent {notified} tracker reminders", failures)


async def _weekly_collection(db: AsyncSession, moment: datetime) -> list[tuple[Opportunity, str | None]]:
    collection = await db.scalar(
        select(Collection)
        .where(Collection.kind == "weekly_top", Collection.published.is_(True), or_(Collection.starts_at.is_(None), Collection.starts_at <= moment), or_(Collection.ends_at.is_(None), Collection.ends_at >= moment))
        .order_by(Collection.starts_at.desc().nulls_last(), Collection.created_at.desc())
        .limit(1)
    )
    if not collection:
        return []
    rows = await db.execute(
        select(Opportunity, Organisation.name)
        .join(CollectionItem, CollectionItem.opportunity_id == Opportunity.id)
        .outerjoin(Organisation, Organisation.id == Opportunity.organisation_id)
        .where(CollectionItem.collection_id == collection.id, _open_opportunity_filter(moment))
        .order_by(CollectionItem.position)
    )
    return [(opportunity, org_name) for opportunity, org_name in rows.all()][:DIGEST_SIZE * 2]


def _closing_key(opportunity: Opportunity) -> float:
    deadline = _aware(opportunity.deadline)
    return deadline.timestamp() if deadline else float("inf")


async def _send_weekly_digest(sessions: SessionFactory, now: datetime | None = None) -> str:
    moment = _now(now)
    year, week, _ = moment.astimezone(LAGOS).isocalendar()
    sent = failures = 0
    async with sessions() as db:
        curated = await _weekly_collection(db, moment)
        pool: list[tuple[Opportunity, str | None]] = []
        if not curated:
            pool = list((await db.execute(
                select(Opportunity, Organisation.name).outerjoin(Organisation, Organisation.id == Opportunity.organisation_id).where(_open_opportunity_filter(moment))
            )).all())
        users = await _users_with(db, "opportunity_digest")
        for user in users:
            try:
                if curated:
                    picks = curated[:DIGEST_SIZE]
                else:
                    profile = await db.scalar(select(RunnerProfile).where(RunnerProfile.user_id == user.id))
                    picks = sorted(pool, key=lambda row: (-calculate_fit(profile, row[0]), _closing_key(row[0])))[:DIGEST_SIZE]
                    picks = sorted(picks, key=lambda row: _closing_key(row[0]))
                if not picks:
                    continue
                items = [{"title": item.title, "org_name": org_name, "deadline": item.deadline, "link": _frontend(f"/app?open={item.id}")} for item, org_name in picks]
                created = await notify(
                    db, user, "weekly_digest", "Your top picks this week", f"{len(items)} verified opportunities picked for you: {', '.join(item['title'] for item in items[:3])}.",
                    dedupe_key=f"weekly_digest:{user.id}:{year}-W{week:02d}",
                    data={"link": "/app", "opportunity_ids": [item.id for item, _ in picks], "curated": bool(curated)},
                    email_template="weekly_digest" if await _emailable(db, user) else None,
                    email_context={"name": user.full_name, "items": items, "link": _frontend("/app")},
                    category="opportunity_digest",
                )
                sent += 1 if created else 0
                await db.commit()
            except Exception:
                await db.rollback()
                failures += 1
                logger.exception("Weekly digest failed for user %s", user.id)
    return _finish("send_weekly_digest", f"sent {sent} weekly digests ({'curated' if curated else 'personalised'})", failures)


async def _send_quota_reset_nudges(sessions: SessionFactory, now: datetime | None = None) -> str:
    from .quota import is_pro  # owner C; imported lazily so quota changes never break worker import

    moment = _now(now)
    today: date = moment.astimezone(LAGOS).date()
    yesterday = today - timedelta(days=1)
    limit = get_settings().free_daily_opportunity_limit
    sent = failures = 0
    async with sessions() as db:
        maxed = (await db.execute(
            select(OpportunityView.user_id)
            .where(OpportunityView.view_date == yesterday)
            .group_by(OpportunityView.user_id)
            .having(func.count(func.distinct(OpportunityView.opportunity_id)) >= limit)
        )).scalars().all()
        if not maxed:
            return "sent 0 quota nudges"
        eligible = {user.id: user for user in await _users_with(db, "opportunity_digest") if user.id in set(maxed)}
        for user in eligible.values():
            try:
                if await is_pro(db, user):
                    continue
                created = await notify(
                    db, user, "quota_reset", f"Your {limit} new picks are ready", f"Your Line refreshed. You can open {limit} new opportunities today.",
                    dedupe_key=f"quota_reset:{user.id}:{today.isoformat()}",
                    data={"link": "/app"},
                    email_template="quota_reset" if await _emailable(db, user) else None,
                    email_context={"name": user.full_name, "link": _frontend("/app")},
                    category="opportunity_digest",
                )
                sent += 1 if created else 0
                await db.commit()
            except Exception:
                await db.rollback()
                failures += 1
                logger.exception("Quota nudge failed for user %s", user.id)
    return _finish("send_quota_reset_nudges", f"sent {sent} quota nudges", failures)

