"""Application tracker helpers: checklist seeding/validation, deadline urgency, summary.

The tracker is the Runner's Locker (saved) plus Trail (Moves) in one view. Everything here
works on rows the Runner already owns, so nothing in this module touches the daily quota.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from .models import Lock, Move, Opportunity, Organisation
from .schemas import (
    ChecklistItemIn,
    TrackerItem,
    TrackerMove,
    TrackerNextDeadline,
    TrackerOpportunity,
    TrackerOrganisation,
    TrackerSummary,
)
from .storage import public_url

LAGOS = ZoneInfo("Africa/Lagos")
SEED_LIMIT = 12
CHECKLIST_LIMIT = 30
LABEL_LIMIT = 120
REMINDER_HORIZON = timedelta(days=366)
DEFAULT_CHECKLIST = ("Read the eligibility criteria", "Prepare your CV", "Submit on the official site")
STAGES = ("planned", "started", "submitted", "landed", "withdrawn")
# Stages where the deadline no longer needs the Runner's attention.
SETTLED = {"submitted", "landed", "withdrawn"}
REMINDABLE_EXCLUDED = ("landed", "withdrawn")


def aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def new_item_id() -> str:
    return uuid4().hex[:12]


def _label(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("label") or value.get("name") or value.get("title") or ""
    text = " ".join(str(value or "").split())
    return text[:LABEL_LIMIT].rstrip()


def seed_checklist(opportunity: Opportunity) -> list[dict[str, Any]]:
    """Required documents then application steps, deduped and capped, or a sensible default."""
    metadata = opportunity.fit_metadata or {}
    labels: list[str] = []
    seen: set[str] = set()
    for group in ("required_documents", "application_steps"):
        values = metadata.get(group) or []
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            continue
        for value in values:
            label = _label(value)
            if label and label.casefold() not in seen:
                seen.add(label.casefold())
                labels.append(label)
    labels = labels[:SEED_LIMIT] or list(DEFAULT_CHECKLIST)
    return [{"id": new_item_id(), "label": label, "done": False} for label in labels]


def merge_checklist(current: Iterable[dict[str, Any]] | None, incoming: list[ChecklistItemIn]) -> list[dict[str, Any]]:
    """Replace the checklist with `incoming`. Known ids are kept; items without an id get one.

    Unknown or duplicate ids are rejected so ids stay stable across clients.
    """
    if len(incoming) > CHECKLIST_LIMIT:
        raise HTTPException(status_code=422, detail=f"A checklist can have at most {CHECKLIST_LIMIT} items")
    known = {str(item.get("id")) for item in current or [] if isinstance(item, dict) and item.get("id")}
    used: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in incoming:
        item_id = item.id
        if item_id is not None:
            if item_id not in known:
                raise HTTPException(status_code=422, detail="Unknown checklist item id")
            if item_id in used:
                raise HTTPException(status_code=422, detail="Duplicate checklist item id")
        else:
            item_id = new_item_id()
            while item_id in known or item_id in used:
                item_id = new_item_id()
        used.add(item_id)
        result.append({"id": item_id, "label": item.label[:LABEL_LIMIT], "done": bool(item.done)})
    return result


def validate_remind_at(value: datetime | None, now: datetime | None = None) -> datetime | None:
    if value is None:
        return None
    value = aware(value)
    moment = now or datetime.now(timezone.utc)
    if value <= moment:
        raise HTTPException(status_code=422, detail="Pick a reminder time in the future")
    if value > moment + REMINDER_HORIZON:
        raise HTTPException(status_code=422, detail="Reminders can be at most a year ahead")
    return value.astimezone(timezone.utc)


def days_left(deadline: datetime | None, now: datetime | None = None) -> int | None:
    """Calendar days (Africa/Lagos) until the deadline; negative once it has passed."""
    deadline = aware(deadline)
    if deadline is None:
        return None
    moment = now or datetime.now(timezone.utc)
    return (deadline.astimezone(LAGOS).date() - moment.astimezone(LAGOS).date()).days


def urgency(deadline: datetime | None, now: datetime | None = None) -> str:
    deadline = aware(deadline)
    if deadline is None:
        return "none"
    moment = now or datetime.now(timezone.utc)
    if deadline <= moment:
        return "closed"
    left = days_left(deadline, moment) or 0
    if left <= 0:
        return "today"
    if left <= 7:
        return "this_week"
    if left <= 30:
        return "soon"
    return "later"


def clean_checklist(value: Any) -> list[dict[str, Any]]:
    """Tolerate legacy/odd stored values: always a list of {id, label, done}."""
    if not isinstance(value, list):
        return []
    items = []
    for item in value:
        if isinstance(item, dict) and item.get("id") and item.get("label"):
            items.append({"id": str(item["id"]), "label": str(item["label"])[:LABEL_LIMIT], "done": bool(item.get("done"))})
    return items


def tracker_item(opportunity: Opportunity, lock: Lock | None, move: Move | None, organisation: Organisation | None, now: datetime | None = None) -> TrackerItem:
    metadata = opportunity.fit_metadata or {}
    source = metadata.get("source") if isinstance(metadata.get("source"), dict) else {}
    org = TrackerOrganisation(id=organisation.id, name=organisation.name, slug=organisation.slug, logo_url=public_url(organisation.logo_key), verified=bool(organisation.verified)) if organisation else None
    brief = TrackerOpportunity(
        id=opportunity.id, title=opportunity.title, category=opportunity.category, location=opportunity.location, deadline=aware(opportunity.deadline),
        application_url=opportunity.application_url, share_code=opportunity.share_code, status=opportunity.status, organisation=org,
        source_name=organisation.name if organisation else (source.get("name") or metadata.get("source_name")),
    )
    move_out = TrackerMove(
        id=move.id, status=move.status, notes=move.notes, updated_at=aware(move.updated_at), remind_at=aware(move.remind_at),
        reminder_sent_at=aware(move.reminder_sent_at), checklist=clean_checklist(move.checklist),
    ) if move else None
    return TrackerItem(
        opportunity=brief, locked=lock is not None, locked_at=aware(lock.created_at) if lock else None, move=move_out,
        days_left=days_left(opportunity.deadline, now), urgency=urgency(opportunity.deadline, now),
    )


def sort_key(item: TrackerItem) -> tuple:
    deadline = item.opportunity.deadline
    return (deadline is None, deadline or datetime.max.replace(tzinfo=timezone.utc), item.opportunity.title.casefold(), item.opportunity.id)


def summarise(items: list[TrackerItem]) -> TrackerSummary:
    summary = TrackerSummary()
    for item in items:
        stage = item.move.status if item.move else "locked"
        if hasattr(summary, stage):
            setattr(summary, stage, getattr(summary, stage) + 1)
        if stage in SETTLED:
            continue
        if item.urgency in ("today", "this_week"):
            summary.closing_this_week += 1
        deadline = item.opportunity.deadline
        if item.urgency != "closed" and deadline and (summary.next_deadline is None or deadline < summary.next_deadline.deadline):
            summary.next_deadline = TrackerNextDeadline(opportunity_id=item.opportunity.id, title=item.opportunity.title, deadline=deadline)
    summary.active = summary.planned + summary.started + summary.submitted
    return summary
