from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import notify as notify_module
from app import task_db, worker
from app.config import get_settings
from app.db import Base
from app.email_templates import TEMPLATES, render
from app.main import app
from app.models import (
    Collection,
    CollectionItem,
    EmailDelivery,
    EmailPreference,
    Lock,
    Move,
    Notification,
    Opportunity,
    OpportunityView,
    RunnerProfile,
    User,
)
from app.notify import (
    notify,
    send_template,
    unsubscribe_token,
    verify_unsubscribe_token,
)
from app.providers import ResendError

LAGOS = ZoneInfo("Africa/Lagos")


class Outbox:
    """Stands in for providers.send_resend_email and records every message."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.error: Exception | None = None

    async def __call__(self, recipient, subject, html, **kwargs):
        if self.error:
            raise self.error
        self.sent.append({"to": recipient, "subject": subject, "html": html, **kwargs})
        return f"msg-{len(self.sent)}", "sent"

    def to(self, email: str) -> list[dict]:
        return [item for item in self.sent if item["to"] == email]


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(notify_module, "send_resend_email", box)

    async def no_broker() -> bool:
        return False

    monkeypatch.setattr(notify_module, "broker_available", no_broker)
    return box


@pytest.fixture
async def sessions():
    async with task_db.task_sessionmaker() as factory:
        async with factory.kw["bind"].begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield factory


def email() -> str:
    return f"runner-{uuid4()}@example.com"


async def make_user(db, *, verified=True, prefs: dict | None = None, interests=None, name="Ada Runner") -> User:
    user = User(email=email(), full_name=name, email_verified=verified)
    db.add(user)
    await db.flush()
    if prefs is not None:
        db.add(EmailPreference(user_id=user.id, transactional=True, opportunity_digest=prefs.get("opportunity_digest", True), deadline_reminders=prefs.get("deadline_reminders", True), source_updates=prefs.get("source_updates", True)))
    if interests:
        db.add(RunnerProfile(user_id=user.id, interests=interests, skills=[]))
    await db.flush()
    return user


async def make_opportunity(db, title: str, *, deadline=None, status="published") -> Opportunity:
    item = Opportunity(title=title, summary=f"{title} summary", category="Fellowship", application_url="https://example.com/apply", source_url="https://example.com", deadline=deadline, status=status)
    db.add(item)
    await db.flush()
    return item


# ------------------------------------------------------------------------------- templates

def test_every_template_renders_subject_html_and_text() -> None:
    hostile = '<script>alert("x")</script>'
    context = {"name": hostile, "link": "https://twual.com/x", "org_name": hostile, "inviter_name": hostile, "role": "admin", "title": hostile, "reason": hostile, "days": 3,
               "items": [{"title": hostile, "org_name": hostile, "deadline": datetime(2026, 1, 9, 12, tzinfo=timezone.utc), "link": "javascript:alert(1)"}]}
    for name in TEMPLATES:
        rendered = render(name, context, unsubscribe_url="https://api.twual.com/u?token=a&b", manage_url="https://twual.com/settings/notifications")
        assert rendered.subject and "\n" not in rendered.subject
        assert "<script>" not in rendered.html, name
        assert rendered.html.startswith("<!DOCTYPE html>")
        assert "Twual, Lagos, Nigeria" in rendered.html and "Twual, Lagos, Nigeria" in rendered.text
        assert len(rendered.html.encode()) < 100_000
        assert "javascript:" not in rendered.html
        assert "token=a&amp;b" in rendered.html  # attribute values are escaped too
    digest = render("weekly_digest", context)
    assert "&lt;script&gt;" in digest.html and "Fri 9 Jan 2026" in digest.html and "Fri 9 Jan 2026" in digest.text


def test_transactional_template_has_no_unsubscribe_link() -> None:
    rendered = render("verify_email", {"name": "Ada", "link": "https://twual.com/auth/verify?token=t"})
    assert "Unsubscribe" not in rendered.html and "https://twual.com/auth/verify?token=t" in rendered.text


# ---------------------------------------------------------------------------- send_template

async def test_transactional_email_ignores_opt_out(sessions, outbox) -> None:
    async with sessions() as db:
        user = await make_user(db, prefs={"opportunity_digest": False, "deadline_reminders": False, "source_updates": False})
        delivery = await send_template(db, user.email, "verify_email", {"name": user.full_name, "link": "https://twual.com/auth/verify?token=t"}, user=user)
        await db.commit()
    assert delivery.status == "sent" and delivery.provider_message_id == "msg-1"
    message = outbox.to(user.email)[0]
    assert message["from_email"] == get_settings().resend_from_email
    assert "List-Unsubscribe" not in (message["headers"] or {})
    assert message["idempotency_key"] == f"email-{delivery.id}" and message["text"]


async def test_preference_opt_out_is_respected(sessions, outbox) -> None:
    async with sessions() as db:
        user = await make_user(db, prefs={"deadline_reminders": False})
        blocked = await send_template(db, user.email, "deadline_reminder", {"name": "Ada", "items": []}, user=user, category="deadline_reminders")
        # A caller that forgets the category still can't bypass the opt-out.
        also_blocked = await send_template(db, user.email, "application_reminder", {"name": "Ada", "title": "X", "days": 3}, user=user)
        allowed = await send_template(db, user.email, "weekly_digest", {"name": "Ada", "items": []}, user=user, category="opportunity_digest")
        await db.commit()
    assert blocked.status == also_blocked.status == "suppressed_preference"
    assert allowed.status == "sent"
    [message] = outbox.to(user.email)
    assert message["from_email"] == get_settings().resend_notifications_from_email
    assert message["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "/notifications/unsubscribe?token=" in message["headers"]["List-Unsubscribe"]


async def test_send_template_never_raises_and_queues_retryable_failures(sessions, outbox, monkeypatch) -> None:
    queued: list[str] = []

    async def broker_up() -> bool:
        return True

    monkeypatch.setattr(notify_module, "broker_available", broker_up)
    monkeypatch.setattr(notify_module, "enqueue_retry", lambda delivery_id, payload, countdown=60: queued.append(delivery_id) or True)
    async with sessions() as db:
        user = await make_user(db)
        outbox.error = ResendError("Resend returned 503", status_code=503, retryable=True)
        retrying = await send_template(db, user.email, "welcome", {"name": "Ada"}, user=user)
        outbox.error = ResendError("Resend returned 422", status_code=422, retryable=False)
        failed = await send_template(db, user.email, "welcome", {"name": "Ada"}, user=user)
        outbox.error = RuntimeError("boom")
        broken = await send_template(db, user.email, "welcome", {"name": "Ada"}, user=user)
        unknown = await send_template(db, user.email, "nope", {}, user=user)
        await db.commit()
    assert retrying.status == "retrying" and queued == [retrying.id]
    assert failed.status == broken.status == unknown.status == "failed"


async def test_deliver_email_task_job_updates_row(sessions, outbox) -> None:
    async with sessions() as db:
        delivery = EmailDelivery(recipient=email(), template="welcome", status="retrying")
        db.add(delivery)
        await db.commit()
    payload = {"to": delivery.recipient, "subject": "Hi", "html": "<p>x</p>", "idempotency_key": f"email-{delivery.id}"}
    outbox.error = ResendError("429", status_code=429, retryable=True)
    assert await worker._deliver_email(sessions, delivery.id, payload, final=False) == "retry"
    assert await worker._deliver_email(sessions, delivery.id, payload, final=True) == "failed"
    outbox.error = None
    assert await worker._deliver_email(sessions, delivery.id, payload, final=False) == "sent"
    async with sessions() as db:
        row = await db.get(EmailDelivery, delivery.id)
    assert row.status == "sent" and row.provider_message_id == "msg-1"


async def test_notify_is_idempotent_on_dedupe_key(sessions, outbox) -> None:
    key = f"test:{uuid4()}"
    async with sessions() as db:
        user = await make_user(db)
        first = await notify(db, user, "welcome", "Welcome", "Hi", dedupe_key=key, email_template="welcome", email_context={"link": "https://twual.com/app"})
        second = await notify(db, user, "welcome", "Welcome", "Hi", dedupe_key=key, email_template="welcome")
        await db.commit()
        count = await db.scalar(select(func.count(Notification.id)).where(Notification.dedupe_key == key))
    assert first is not None and first.title == "Welcome"
    assert second is None and count == 1
    assert len(outbox.to(user.email)) == 1


# ------------------------------------------------------------------------------ unsubscribe

def test_unsubscribe_token_valid_invalid_and_tampered() -> None:
    token = unsubscribe_token("user-1", "deadline_reminders")
    assert verify_unsubscribe_token(token) == ("user-1", "deadline_reminders")
    payload, signature = token.split(".")
    forged_payload = notify_module._b64(b"user-2:deadline_reminders")
    assert verify_unsubscribe_token(f"{forged_payload}.{signature}") is None
    assert verify_unsubscribe_token(f"{payload}.{signature[:-2]}AA") is None
    assert verify_unsubscribe_token("garbage") is None
    assert verify_unsubscribe_token("") is None
    assert verify_unsubscribe_token(None) is None
    with pytest.raises(ValueError):
        unsubscribe_token("user-1", "transactional")


def _register(client: TestClient) -> tuple[str, dict]:
    response = client.post("/api/v1/auth/register", json={"email": email(), "full_name": "Notify Runner", "password": "password123", "accept_terms": True})
    assert response.status_code == 201
    access = response.json()["access_token"]
    me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {access}"}).json()
    return me["id"], {"Authorization": f"Bearer {access}"}


def test_unsubscribe_endpoints() -> None:
    with TestClient(app) as client:
        user_id, headers = _register(client)
        token = unsubscribe_token(user_id, "opportunity_digest")
        page = client.get(f"/api/v1/notifications/unsubscribe?token={token}")
        assert page.status_code == 200 and "<form" in page.text
        # GET only confirms (mail scanners prefetch links); nothing changes yet.
        assert client.get("/api/v1/me/email-preferences", headers=headers).json()["opportunity_digest"] is True
        done = client.post(f"/api/v1/notifications/unsubscribe?token={token}", data={"List-Unsubscribe": "One-Click"})
        assert done.status_code == 200 and "unsubscribed" in done.text
        prefs = client.get("/api/v1/me/email-preferences", headers=headers).json()
        assert prefs["opportunity_digest"] is False and prefs["deadline_reminders"] is True and prefs["transactional"] is True
        tampered = token[:-3] + ("AAA" if not token.endswith("AAA") else "BBB")
        assert client.post(f"/api/v1/notifications/unsubscribe?token={tampered}").status_code == 400
        assert client.get("/api/v1/notifications/unsubscribe?token=nope").status_code == 400
        everything = unsubscribe_token(user_id, "all")
        assert client.post(f"/api/v1/notifications/unsubscribe?token={everything}").status_code == 200
        prefs = client.get("/api/v1/me/email-preferences", headers=headers).json()
        assert not any(prefs[key] for key in ("opportunity_digest", "deadline_reminders", "source_updates"))
        gone = unsubscribe_token(str(uuid4()), "all")
        assert client.post(f"/api/v1/notifications/unsubscribe?token={gone}").status_code == 404


# -------------------------------------------------------------------------------- endpoints

async def test_notification_endpoints(sessions) -> None:
    with TestClient(app) as client:
        user_id, headers = _register(client)
        other_id, other_headers = _register(client)
        async with sessions() as db:
            base = datetime.now(timezone.utc) - timedelta(hours=1)
            for index in range(3):
                db.add(Notification(user_id=user_id, notification_type="t", title=f"N{index}", body="b", data={"link": "/app"}, dedupe_key=f"ep:{uuid4()}", created_at=base + timedelta(minutes=index)))
            other = Notification(user_id=other_id, notification_type="t", title="Other", body="b", data={}, dedupe_key=f"ep:{uuid4()}")
            db.add(other)
            await db.commit()
        listing = client.get("/api/v1/notifications", headers=headers).json()
        assert [item["title"] for item in listing] == ["N2", "N1", "N0"]
        assert client.get("/api/v1/notifications/unread-count", headers=headers).json() == {"count": 3}
        older = client.get("/api/v1/notifications", headers=headers, params={"before": listing[0]["created_at"], "limit": 1}).json()
        assert [item["title"] for item in older] == ["N1"]
        read = client.post(f"/api/v1/notifications/{listing[0]['id']}/read", headers=headers)
        assert read.status_code == 200 and read.json()["read_at"]
        assert [item["title"] for item in client.get("/api/v1/notifications?unread_only=true", headers=headers).json()] == ["N1", "N0"]
        assert client.post(f"/api/v1/notifications/{other.id}/read", headers=headers).status_code == 404
        assert client.post("/api/v1/notifications/read-all", headers=headers).json() == {"updated": 2}
        assert client.get("/api/v1/notifications/unread-count", headers=headers).json() == {"count": 0}
        assert client.get("/api/v1/notifications/unread-count", headers=other_headers).json() == {"count": 1}
        assert client.get("/api/v1/notifications").status_code == 401
        assert client.get("/api/v1/notifications?limit=500", headers=headers).status_code == 422
        patched = client.patch("/api/v1/me/email-preferences", headers=headers, json={"deadline_reminders": False, "transactional": False})
        assert patched.status_code == 200 and patched.json()["status"] == "updated"
        prefs = client.get("/api/v1/me/email-preferences", headers=headers).json()
        assert prefs == {"transactional": True, "opportunity_digest": True, "deadline_reminders": False, "source_updates": True}
        assert client.patch("/api/v1/me/preferences", headers=headers, json={"source_updates": False}).status_code == 200


# --------------------------------------------------------------------------------- beat jobs

async def test_deadline_reminders_select_buckets_and_dedupe(sessions, outbox) -> None:
    now = datetime.now(timezone.utc)
    async with sessions() as db:
        runner = await make_user(db)
        quiet = await make_user(db, prefs={"deadline_reminders": False})
        unverified = await make_user(db, verified=False)
        week = await make_opportunity(db, f"Week {uuid4()}", deadline=now + timedelta(days=7))
        day = await make_opportunity(db, f"Day {uuid4()}", deadline=now + timedelta(hours=20))
        far = await make_opportunity(db, f"Far {uuid4()}", deadline=now + timedelta(days=12))
        closed = await make_opportunity(db, f"Closed {uuid4()}", deadline=now + timedelta(days=1), status="expired")
        for user in (runner, quiet, unverified):
            for item in (week, day, far, closed):
                db.add(Lock(user_id=user.id, opportunity_id=item.id))
        await db.commit()
    await worker._notify_deadlines(sessions, now=now)
    [message] = outbox.to(runner.email)
    assert week.title in message["html"] and day.title in message["html"] and far.title not in message["html"] and closed.title not in message["html"]
    assert message["subject"] == "2 of your Locks close soon"
    assert outbox.to(quiet.email) == [] and outbox.to(unverified.email) == []
    async with sessions() as db:
        quiet_rows = await db.scalar(select(func.count(Notification.id)).where(Notification.user_id == quiet.id))
    assert quiet_rows == 2  # in-app reminders still arrive when email is off
    await worker._notify_deadlines(sessions, now=now + timedelta(hours=1))
    assert len(outbox.to(runner.email)) == 1  # deduped per user, opportunity and bucket


async def test_application_reminders_pick_stale_in_progress_moves(sessions, outbox) -> None:
    now = datetime.now(timezone.utc)
    async with sessions() as db:
        runner = await make_user(db)
        items = {name: await make_opportunity(db, f"{name} {uuid4()}", deadline=now + timedelta(days=30)) for name in ("three", "seven", "fresh", "submitted", "ancient")}
        for name, status, age in (("three", "started", 3), ("seven", "started", 7), ("fresh", "started", 1), ("submitted", "submitted", 3), ("ancient", "started", 40)):
            db.add(Move(user_id=runner.id, opportunity_id=items[name].id, status=status, updated_at=now - timedelta(days=age, hours=1)))
        await db.commit()
    await worker._notify_applications(sessions, now=now)
    subjects = sorted(message["subject"] for message in outbox.to(runner.email))
    assert subjects == sorted([f"Finish your application: {items['three'].title}", f"Finish your application: {items['seven'].title}"])
    await worker._notify_applications(sessions, now=now + timedelta(hours=2))
    assert len(outbox.to(runner.email)) == 2


async def test_weekly_digest_personalised_then_curated(sessions, outbox) -> None:
    now = datetime(2027, 3, 1, 6, tzinfo=timezone.utc)  # a Monday, 07:00 Lagos
    keyword = f"zebra{uuid4().hex[:8]}"
    async with sessions() as db:
        fan = await make_user(db, interests=[keyword])
        opted_out = await make_user(db, prefs={"opportunity_digest": False}, interests=[keyword])
        matches = [await make_opportunity(db, f"{keyword} pick {index}", deadline=now + timedelta(days=10 + index)) for index in range(5)]
        await make_opportunity(db, f"{keyword} expired", deadline=now - timedelta(days=1))
        await db.commit()
    await worker._send_weekly_digest(sessions, now=now)
    [message] = outbox.to(fan.email)
    assert all(item.title in message["html"] for item in matches) and "expired" not in message["html"]
    assert message["html"].index("pick 0") < message["html"].index("pick 4")  # closing soonest first
    assert outbox.to(opted_out.email) == []
    async with sessions() as db:
        curated_item = await make_opportunity(db, f"Curated {uuid4()}", deadline=now + timedelta(days=60))
        collection = Collection(slug=f"weekly-{uuid4()}", title="Top", kind="weekly_top", published=True, starts_at=now, ends_at=now + timedelta(days=14))
        db.add(collection)
        await db.flush()
        db.add(CollectionItem(collection_id=collection.id, opportunity_id=curated_item.id, position=0))
        await db.commit()
    try:
        await worker._send_weekly_digest(sessions, now=now + timedelta(days=7))
        latest = outbox.to(fan.email)[-1]
        assert len(outbox.to(fan.email)) == 2 and curated_item.title in latest["html"] and matches[0].title not in latest["html"]
        await worker._send_weekly_digest(sessions, now=now + timedelta(days=7, hours=1))
        assert len(outbox.to(fan.email)) == 2
    finally:
        async with sessions() as db:
            (await db.get(Collection, collection.id)).published = False
            await db.commit()


async def test_quota_reset_nudge_only_for_users_who_hit_the_limit(sessions, outbox) -> None:
    now = datetime(2027, 5, 4, 6, 30, tzinfo=timezone.utc)  # 07:30 Lagos
    yesterday = now.astimezone(LAGOS).date() - timedelta(days=1)
    limit = get_settings().free_daily_opportunity_limit
    async with sessions() as db:
        maxed = await make_user(db)
        almost = await make_user(db)
        opted_out = await make_user(db, prefs={"opportunity_digest": False})
        earlier = await make_user(db)
        items = [await make_opportunity(db, f"Quota {index} {uuid4()}") for index in range(limit)]
        for user, count, day in ((maxed, limit, yesterday), (almost, limit - 1, yesterday), (opted_out, limit, yesterday), (earlier, limit, yesterday - timedelta(days=1))):
            for item in items[:count]:
                db.add(OpportunityView(user_id=user.id, opportunity_id=item.id, view_date=day))
        await db.commit()
    await worker._send_quota_reset_nudges(sessions, now=now)
    assert [message["subject"] for message in outbox.to(maxed.email)] == [f"Your {limit} new picks are ready"]
    assert outbox.to(almost.email) == outbox.to(opted_out.email) == outbox.to(earlier.email) == []
    await worker._send_quota_reset_nudges(sessions, now=now + timedelta(minutes=5))
    assert len(outbox.to(maxed.email)) == 1


async def test_expire_opportunities(sessions) -> None:
    now = datetime.now(timezone.utc)
    async with sessions() as db:
        old = await make_opportunity(db, "Old", deadline=now - timedelta(hours=1))
        live = await make_opportunity(db, "Live", deadline=now + timedelta(days=1))
        await db.commit()
    await worker._expire_opportunities(sessions, now=now)
    async with sessions() as db:
        assert (await db.get(Opportunity, old.id)).status == "expired"
        assert (await db.get(Opportunity, live.id)).status == "published"


async def test_job_reports_failure_instead_of_success(sessions, outbox, monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    async with sessions() as db:
        user = await make_user(db)
        item = await make_opportunity(db, f"Fails {uuid4()}", deadline=now + timedelta(days=3))
        db.add(Lock(user_id=user.id, opportunity_id=item.id))
        await db.commit()

    async def broken_notify(*args, **kwargs):
        raise RuntimeError("database hiccup")

    monkeypatch.setattr(worker, "notify", broken_notify)
    with pytest.raises(worker.TaskFailures):
        await worker._notify_deadlines(sessions, now=now)


async def test_site_metrics_job_skips_when_module_missing(sessions, monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.endswith("site_metrics"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert (await worker._refresh_site_metrics(sessions)).startswith("skipped")


# --------------------------------------------------------------------------- celery wrapper

def test_celery_task_disposes_its_engine(monkeypatch) -> None:
    from sqlalchemy.ext.asyncio import AsyncEngine

    created, disposed = [], []
    real_create, real_dispose = task_db.create_task_engine, AsyncEngine.dispose

    def tracking_create(raw_url=None):
        engine = real_create(raw_url)
        created.append(id(engine))
        return engine

    async def tracking_dispose(self, *args, **kwargs):
        disposed.append(id(self))
        await real_dispose(self, *args, **kwargs)

    monkeypatch.setattr(task_db, "create_task_engine", tracking_create)
    monkeypatch.setattr(AsyncEngine, "dispose", tracking_dispose)
    assert worker.expire_opportunities.run().startswith("expired")

    async def explode(sessions):
        raise RuntimeError("job failed")

    monkeypatch.setattr(worker, "_expire_opportunities", explode)
    with pytest.raises(RuntimeError):
        worker.expire_opportunities.run()
    assert len(created) == 2 and set(created) <= set(disposed)


def test_beat_schedule_uses_lagos_crontab() -> None:
    schedule = worker.celery_app.conf.beat_schedule
    assert worker.celery_app.conf.timezone == "Africa/Lagos"
    digest = schedule["weekly-digest-monday"]["schedule"]
    assert digest.hour == {7} and digest.minute == {0} and digest.day_of_week == {1}
    assert schedule["deadline-reminders-daily"]["schedule"].hour == {8}
    assert schedule["application-reminders-daily"]["schedule"].hour == {18}
    assert schedule["quota-reset-nudge-daily"]["schedule"].minute == {30}
    assert schedule["enforce-retention-daily"]["schedule"].hour == {2}
    assert schedule["refresh-site-metrics"]["schedule"].minute == {0, 30}

