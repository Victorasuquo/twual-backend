"""Application tracker: GET /tracker, PATCH /trail/{id}, checklist seeding and Runner-set reminders."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from helpers_runner import install_quota, make_pro, register, relaxed_rate_limits, run_db, seed
from sqlalchemy import func, select, update

from app import notify as notify_module
from app import worker
from app.db import SessionLocal
from app.main import app
from app.models import EmailDelivery, MoveStep, Notification, User
from app.tracker import DEFAULT_CHECKLIST, urgency

__all__ = ["relaxed_rate_limits"]  # autouse fixture

NOW = datetime.now(timezone.utc)


def _runner(client, monkeypatch) -> tuple[dict, str]:
    install_quota(monkeypatch)
    headers, user_id = register(client)
    make_pro(client, user_id)
    return headers, user_id


def _move(client, headers, opportunity_id: str, status: str = "planned") -> dict:
    response = client.post(f"/api/v1/opportunities/{opportunity_id}/move", headers=headers, json={"status": status})
    assert response.status_code == 200, response.text
    return response.json()


def test_urgency_buckets() -> None:
    assert urgency(None) == "none"
    assert urgency(NOW - timedelta(minutes=1)) == "closed"
    assert urgency(NOW + timedelta(days=3), NOW) == "this_week"
    assert urgency(NOW + timedelta(days=20), NOW) == "soon"
    assert urgency(NOW + timedelta(days=90), NOW) == "later"


def test_tracker_orders_by_deadline_and_summarises(monkeypatch) -> None:
    with TestClient(app) as client:
        headers, _ = _runner(client, monkeypatch)
        token = f"tr{uuid4().hex[:10]}"
        later, rolling, soonest, mid, done = seed(client, [
            {"title": f"{token} later", "deadline": NOW + timedelta(days=60)},
            {"title": f"{token} rolling", "deadline": None},
            {"title": f"{token} soonest", "deadline": NOW + timedelta(days=2)},
            {"title": f"{token} mid", "deadline": NOW + timedelta(days=12)},
            {"title": f"{token} done", "deadline": NOW + timedelta(days=1)},
        ], {"name": "Tracker Org", "verified": True, "logo_key": None})
        for opportunity_id in (later, rolling, soonest):
            assert client.post(f"/api/v1/opportunities/{opportunity_id}/lock", headers=headers).status_code == 201
        _move(client, headers, soonest, "started")
        _move(client, headers, mid, "planned")
        _move(client, headers, done, "submitted")

        body = client.get("/api/v1/tracker", headers=headers).json()
        assert [item["opportunity"]["id"] for item in body["items"]] == [done, soonest, mid, later, rolling]
        by_id = {item["opportunity"]["id"]: item for item in body["items"]}
        assert by_id[later]["locked"] is True and by_id[later]["locked_at"] and by_id[later]["move"] is None
        assert by_id[mid]["locked"] is False and by_id[mid]["move"]["status"] == "planned"
        assert by_id[soonest]["urgency"] == "this_week" and by_id[soonest]["days_left"] in (1, 2, 3)
        assert by_id[mid]["urgency"] == "soon" and by_id[later]["urgency"] == "later"
        assert by_id[rolling]["urgency"] == "none" and by_id[rolling]["days_left"] is None
        org = by_id[later]["opportunity"]["organisation"]
        assert org["name"] == "Tracker Org" and org["verified"] is True
        assert by_id[later]["opportunity"]["application_url"] == "https://example.com/apply"
        summary = body["summary"]
        assert (summary["locked"], summary["planned"], summary["started"], summary["submitted"], summary["landed"]) == (2, 1, 1, 1, 0)
        assert summary["active"] == 3
        assert summary["closing_this_week"] == 1  # the submitted one no longer needs attention
        assert summary["next_deadline"]["opportunity_id"] == soonest

        other, _ = _runner(client, monkeypatch)
        assert client.get("/api/v1/tracker", headers=other).json() == {"items": [], "summary": {**{key: 0 for key in summary if key != "next_deadline"}, "next_deadline": None}}


def test_move_seeds_checklist_from_documents_and_steps(monkeypatch) -> None:
    with TestClient(app) as client:
        headers, _ = _runner(client, monkeypatch)
        token = f"ck{uuid4().hex[:10]}"
        long_label = "x" * 300
        rich, bare = seed(client, [
            {"title": f"{token} rich", "fit_metadata": {"required_documents": ["CV", "Transcript", "cv", long_label], "application_steps": ["Write an essay", "Transcript"] + [f"Step {n}" for n in range(20)]}},
            {"title": f"{token} bare"},
        ])
        checklist = _move(client, headers, rich)["checklist"]
        labels = [item["label"] for item in checklist]
        assert labels[:4] == ["CV", "Transcript", "x" * 120, "Write an essay"]
        assert len(labels) == 12 and len({item["id"] for item in checklist}) == 12 and not any(item["done"] for item in checklist)
        assert [item["label"] for item in _move(client, headers, bare)["checklist"]] == list(DEFAULT_CHECKLIST)
        # Moving again keeps the existing checklist and its ids.
        assert _move(client, headers, rich, "started")["checklist"] == checklist


def test_patch_updates_fields_validates_and_records_history(monkeypatch) -> None:
    with TestClient(app) as client:
        headers, user_id = _runner(client, monkeypatch)
        [opportunity_id] = seed(client, [{"title": f"pt{uuid4().hex[:10]} role"}])
        url = f"/api/v1/trail/{opportunity_id}"
        assert client.patch(url, headers=headers, json={"notes": "x"}).status_code == 404  # no Move yet
        seeded = _move(client, headers, opportunity_id)["checklist"]

        ticked = [{**seeded[0], "done": True}, *seeded[1:], {"label": "  Ask a referee  "}]
        remind = (NOW + timedelta(days=2)).isoformat()
        response = client.patch(url, headers=headers, json={"checklist": ticked, "notes": "Draft in Docs", "remind_at": remind})
        assert response.status_code == 200, response.text
        move = response.json()["move"]
        assert move["checklist"][0] == {**seeded[0], "done": True}
        assert move["checklist"][-1]["label"] == "Ask a referee" and move["checklist"][-1]["id"] not in {item["id"] for item in seeded}
        assert move["notes"] == "Draft in Docs" and move["remind_at"] and move["status"] == "planned"

        # Partial: only the status changes, notes/checklist/reminder stay.
        moved = client.patch(url, headers=headers, json={"status": "submitted"}).json()["move"]
        assert moved["status"] == "submitted" and moved["notes"] == "Draft in Docs" and moved["checklist"] == move["checklist"] and moved["remind_at"]
        client.patch(url, headers=headers, json={"status": "submitted", "notes": "same stage"})
        history = client.get(f"/api/v1/trail/{opportunity_id}/history", headers=headers).json()
        assert [step["status"] for step in history] == ["planned", "submitted"]

        async def count_steps(db):
            return await db.scalar(select(func.count()).select_from(MoveStep).where(MoveStep.user_id == user_id))
        assert run_db(client, count_steps) == 2

        # Clearing the reminder.
        assert client.patch(url, headers=headers, json={"remind_at": None}).json()["move"]["remind_at"] is None

        bad = [
            {"remind_at": (NOW - timedelta(hours=1)).isoformat()},
            {"remind_at": (NOW + timedelta(days=400)).isoformat()},
            {"checklist": [{"label": "ok"}] * 31},
            {"checklist": [{"label": ""}]},
            {"checklist": [{"label": "   "}]},
            {"checklist": [{"label": "y" * 121}]},
            {"checklist": [{"id": "not-a-real-id", "label": "Forged"}]},
            {"checklist": [{"id": seeded[0]["id"], "label": "a"}, {"id": seeded[0]["id"], "label": "b"}]},
            {"status": "hired"},
            {"notes": "n" * 2001},
        ]
        for payload in bad:
            assert client.patch(url, headers=headers, json=payload).status_code == 422, payload

        stranger, _ = _runner(client, monkeypatch)
        assert client.patch(url, headers=stranger, json={"notes": "mine now"}).status_code == 404
        assert client.get("/api/v1/tracker", headers=headers).json()["items"][0]["move"]["notes"] == "same stage"


def test_tracker_reminder_sends_once_and_resets_when_changed(monkeypatch) -> None:
    sent: list[dict] = []

    async def outbox(recipient, subject, html, **kwargs):
        sent.append({"to": recipient, "subject": subject})
        return f"msg-{len(sent)}", "sent"

    async def no_broker() -> bool:
        return False

    monkeypatch.setattr(notify_module, "send_resend_email", outbox)
    monkeypatch.setattr(notify_module, "broker_available", no_broker)
    with TestClient(app) as client:
        headers, user_id = _runner(client, monkeypatch)
        title = f"rm{uuid4().hex[:10]} grant"
        [opportunity_id, landed_id] = seed(client, [{"title": title}, {"title": f"{title} landed"}])

        async def verify(db):
            await db.execute(update(User).where(User.id == user_id).values(email_verified=True))
        run_db(client, verify)
        email = client.get("/api/v1/me", headers=headers).json()["email"]
        _move(client, headers, opportunity_id, "started")
        _move(client, headers, landed_id, "started")
        remind_at = NOW + timedelta(hours=3)
        url = f"/api/v1/trail/{opportunity_id}"
        assert client.patch(url, headers=headers, json={"remind_at": remind_at.isoformat()}).status_code == 200
        client.patch(f"/api/v1/trail/{landed_id}", headers=headers, json={"remind_at": remind_at.isoformat(), "status": "landed"})

        client.portal.call(worker._send_tracker_reminders, SessionLocal, remind_at - timedelta(minutes=5))
        assert [item for item in sent if item["to"] == email and item["subject"].startswith("Reminder:")] == []  # not due yet
        client.portal.call(worker._send_tracker_reminders, SessionLocal, remind_at + timedelta(minutes=5))
        client.portal.call(worker._send_tracker_reminders, SessionLocal, remind_at + timedelta(hours=1))
        mine = [item for item in sent if item["to"] == email and item["subject"].startswith("Reminder:")]
        assert [item["subject"] for item in mine] == [f"Reminder: {title}"]  # once, and not for the landed one

        async def reminders(db):
            notes = (await db.scalars(select(Notification).where(Notification.user_id == user_id, Notification.notification_type == "tracker_reminder"))).all()
            deliveries = await db.scalar(select(func.count()).select_from(EmailDelivery).where(EmailDelivery.user_id == user_id, EmailDelivery.template == "tracker_reminder"))
            return [note.data for note in notes], deliveries
        data, deliveries = run_db(client, reminders)
        assert deliveries == 1 and len(data) == 1 and data[0]["link"] == f"/app/tracker?open={opportunity_id}"
        item = client.get("/api/v1/tracker", headers=headers).json()["items"]
        assert next(row for row in item if row["opportunity"]["id"] == opportunity_id)["move"]["reminder_sent_at"]

        # A new reminder time re-arms it.
        later = NOW + timedelta(days=1)
        patched = client.patch(url, headers=headers, json={"remind_at": later.isoformat()}).json()["move"]
        assert patched["reminder_sent_at"] is None
        client.portal.call(worker._send_tracker_reminders, SessionLocal, later + timedelta(minutes=1))
        assert len([item for item in sent if item["to"] == email and item["subject"].startswith("Reminder:")]) == 2


def test_beat_schedule_runs_tracker_reminders_hourly() -> None:
    entry = worker.celery_app.conf.beat_schedule["tracker-reminders-hourly"]
    assert entry["task"] == "app.worker.send_tracker_reminders" and entry["schedule"].minute == {0}
