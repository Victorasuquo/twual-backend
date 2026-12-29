"""Share links, logged-out opportunity/reel pages and OG metadata."""
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.reels as reels_module
import app.routers.public as public_router
from app.config import get_settings
from app.main import app
from app.models import OpportunityEvent, OpportunityStatus, OpportunityView, Organisation, ShareLink
from tests.test_reels import (
    API,
    h,
    make_admin,
    make_opportunity,
    make_org,
    oembed_handler,
    register,
    run,
    yt,
)


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(reels_module, "oembed_transport", httpx.MockTransport(oembed_handler))
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


def test_share_opportunity_logged_out_flow() -> None:
    with TestClient(app) as client:
        owner_token, _, org_id = make_org(client, verified=True)
        item = make_opportunity(client, org_id)
        assert client.post(f"{API}/share", json={"target_type": "opportunity", "target_id": item.id}).status_code == 401
        created = client.post(f"{API}/share", headers=h(owner_token), json={"target_type": "opportunity", "target_id": item.id, "channel": "whatsapp"})
        assert created.status_code == 201
        body = created.json()
        frontend = get_settings().frontend_url.rstrip("/")
        assert body["url"] == f"{frontend}/s/{body['code']}"
        assert body["target_url"] == f"{frontend}/o/{item.share_code}"
        again = client.post(f"{API}/share", headers=h(owner_token), json={"target_type": "opportunity", "target_id": item.id, "channel": "whatsapp"}).json()
        assert again["code"] == body["code"]  # one link per sharer and channel

        async def events(db):
            return list((await db.scalars(select(OpportunityEvent).where(OpportunityEvent.opportunity_id == item.id, OpportunityEvent.event_type == "share"))).all())
        recorded = run(client, events)
        assert len(recorded) == 2 and recorded[0].organisation_id == org_id

        # OG lookups by crawlers do not count as opens; humans resolving the link do.
        og = client.get(f"{API}/public/og/{body['code']}").json()
        assert og["title"] == item.title and og["target_type"] == "opportunity" and og["share_code"] == item.share_code
        assert og["url"] == body["target_url"] and og["image"].startswith("http") and "Lagos Fund" in og["description"]
        resolved = client.get(f"{API}/public/s/{body['code']}")
        assert resolved.status_code == 200 and resolved.json() == {"target_type": "opportunity", "share_code": item.share_code, "target_url": body["target_url"]}
        client.get(f"{API}/public/s/{body['code']}")

        async def opens(db):
            return (await db.scalar(select(ShareLink).where(ShareLink.code == body["code"]))).open_count
        assert run(client, opens) == 2
        assert client.get(f"{API}/public/s/doesnotexist").status_code == 404
        assert client.get(f"{API}/public/s/bad%20code!").status_code == 404

        page = client.get(f"{API}/public/opportunities/{item.share_code}")
        assert page.status_code == 200 and page.headers["cache-control"].startswith("public")
        data = page.json()
        assert data["fit_score"] is None and data["fit_reason"] is None and data["is_locked"] is False
        assert data["organisation"]["id"] == org_id and data["organisation"]["verified"] is True and data["organisation"]["slug"]
        assert data["share_code"] == item.share_code


def test_signed_in_share_view_is_recorded_and_never_quota_blocked(monkeypatch) -> None:
    with TestClient(app) as client:
        item = make_opportunity(client)
        token, user_id = register(client)
        calls = []

        async def exhausted(db, user, ids, source):
            calls.append((user.id, list(ids), source))
            db.add(OpportunityView(user_id=user.id, opportunity_id=ids[0], view_date=datetime.now(timezone.utc).date(), source=source))
            return set()  # quota used up: the shared link must still open
        monkeypatch.setattr(public_router, "admit", exhausted)
        page = client.get(f"{API}/public/opportunities/{item.share_code}", headers=h(token))
        assert page.status_code == 200 and page.json()["id"] == item.id
        assert page.headers["cache-control"] == "private, no-store"
        assert calls == [(user_id, [item.id], "share")]
        # An invalid token is just anonymous.
        assert client.get(f"{API}/public/opportunities/{item.share_code}", headers=h("garbage")).status_code == 200


def test_unpublished_and_suspended_are_not_public() -> None:
    with TestClient(app) as client:
        draft = make_opportunity(client, status=OpportunityStatus.DRAFT)
        assert client.get(f"{API}/public/opportunities/{draft.share_code}").status_code == 404
        admin_token, _ = make_admin(client)
        assert client.post(f"{API}/share", headers=h(admin_token), json={"target_type": "opportunity", "target_id": draft.id}).status_code == 404
        assert client.get(f"{API}/public/og/{draft.share_code}?kind=opportunity").status_code == 404
        _, _, org_id = make_org(client, verified=True)
        item = make_opportunity(client, org_id)
        code = client.post(f"{API}/share", headers=h(admin_token), json={"target_type": "opportunity", "target_id": item.id}).json()["code"]

        async def suspend(db):
            (await db.get(Organisation, org_id)).status = "suspended"
        run(client, suspend)
        assert client.get(f"{API}/public/opportunities/{item.share_code}").status_code == 404
        assert client.get(f"{API}/public/s/{code}").status_code == 404
        assert client.post(f"{API}/share", json={"target_type": "other", "target_id": item.id}).status_code == 422
        assert client.post(f"{API}/share", json={"target_type": "opportunity", "target_id": item.id, "channel": "<script>"}).status_code == 422


def test_share_reel_and_public_reel() -> None:
    with TestClient(app) as client:
        admin_token, _ = make_admin(client)
        token, user_id = register(client)
        reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": yt(), "caption": "Apply before Friday"}).json()
        pending_org_token, _, pending_org = make_org(client, verified=False)
        pending = client.post(f"{API}/sources/{pending_org}/reels", headers=h(pending_org_token), json={"url": yt()}).json()
        assert client.post(f"{API}/share", json={"target_type": "reel", "target_id": pending["id"]}).status_code == 404
        created = client.post(f"{API}/share", headers=h(token), json={"target_type": "reel", "target_id": reel["id"], "channel": "copy"}).json()
        assert created["target_url"].endswith(f"/r/{reel['share_code']}")

        async def sharer(db):
            return (await db.scalar(select(ShareLink).where(ShareLink.code == created["code"]))).sharer_user_id
        assert run(client, sharer) == user_id
        public = client.get(f"{API}/public/reels/{reel['share_code']}")
        assert public.status_code == 200 and public.json()["id"] == reel["id"] and public.json()["stats"]["views"] == 0
        og = client.get(f"{API}/public/og/{reel['share_code']}?kind=reel").json()
        assert og["image"].startswith("https://") and og["target_type"] == "reel" and "Apply before Friday" in og["description"]
        assert client.get(f"{API}/public/reels/{pending['share_code']}").status_code == 404
        assert client.get(f"{API}/public/og/{uuid4().hex[:8]}").status_code == 404


def test_free_runner_cannot_share_a_locked_opportunity_until_unlocked(monkeypatch) -> None:
    with TestClient(app) as client:
        _, _, org_id = make_org(client, verified=True)
        item = make_opportunity(client, org_id)
        token, user_id = register(client)
        share = {"target_type": "opportunity", "target_id": item.id}
        assert client.post(f"{API}/share", headers=h(token), json=share).status_code == 402

        async def unlock(db):
            from app.models import User as UserModel
            from app.quota import admit
            await admit(db, await db.get(UserModel, user_id), [item.id], "detail")
        run(client, unlock)
        created = client.post(f"{API}/share", headers=h(token), json=share)
        assert created.status_code == 201 and created.json()["share_code"] == item.share_code


def test_renaming_a_verified_org_removes_verification() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=True)
        renamed = client.patch(f"{API}/sources/{org_id}", headers=h(token), json={"name": "Federal Scholarship Board"})
        assert renamed.status_code == 200 and renamed.json()["verified"] is False
        assert renamed.json()["verification_tier"] == "listed"
        assert client.get(f"{API}/sources/{org_id}", headers=h(token)).json()["verification_status"] == "pending"
        # Non-identity edits on a verified org keep the badge.
        token2, _, org2 = make_org(client, verified=True)
        kept = client.patch(f"{API}/sources/{org2}", headers=h(token2), json={"description": "We fund research."})
        assert kept.json()["verified"] is True


def test_new_org_does_not_publish_the_creators_login_email() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=True)
        assert client.get(f"{API}/sources/{org_id}", headers=h(token)).json()["contact_email"] is None


def test_shared_reel_is_a_preview_until_signed_in() -> None:
    with TestClient(app) as client:
        admin_token, _ = make_admin(client)
        reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": yt(), "title": "Fund tour"}).json()
        preview = client.get(f"{API}/public/reels/{reel['share_code']}").json()
        assert preview["title"] == "Fund tour" and preview["requires_sign_in"] is True
        assert preview["provider_video_id"] is None and preview["source_url"] is None and preview["embed_url"] is None
        viewer, _ = register(client)
        full = client.get(f"{API}/public/reels/{reel['share_code']}", headers=h(viewer)).json()
        assert full["provider_video_id"] and full["requires_sign_in"] is False
