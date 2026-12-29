"""Reels: URL parsing, oEmbed enrichment, intake/moderation, feed, watch tracking, analytics."""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import app.reels as reels_module
from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import (
    Opportunity,
    OpportunityStatus,
    OpportunityView,
    Organisation,
    Reel,
    User,
    WatchSession,
)
from app.reels import ParsedVideo, enrich, parse_video_url

API = "/api/v1"


def oembed_handler(request: httpx.Request) -> httpx.Response:
    if "oembed" in str(request.url):
        return httpx.Response(200, json={"title": "Fellowship explainer", "thumbnail_url": "https://i.ytimg.com/vi/x/hq.jpg"})
    return httpx.Response(404)


@pytest.fixture(autouse=True)
def mock_oembed(monkeypatch):
    monkeypatch.setattr(reels_module, "oembed_transport", httpx.MockTransport(oembed_handler))
    # These tests make many requests from one client; the per-IP limiter is tested elsewhere.
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


# --- helpers -------------------------------------------------------------------------------------

def register(client: TestClient, domain: str = "example.org") -> tuple[str, str]:
    email = f"user-{uuid4()}@{domain}"
    response = client.post(f"{API}/auth/register", json={"email": email, "full_name": "Ada Runner", "password": "password123", "accept_terms": True})
    assert response.status_code == 201, response.text
    body = response.json()
    token = body["access_token"]
    me = client.get(f"{API}/me", headers=h(token)).json()
    return token, me["id"]


def h(token: str | None = None, anon: str | None = None) -> dict:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if anon:
        headers["X-Twual-Anon"] = anon
    return headers


def run(client: TestClient, fn):
    async def wrapper():
        async with SessionLocal() as db:
            result = await fn(db)
            await db.commit()
            return result
    return client.portal.call(wrapper)


def set_user(client, user_id, **values):
    async def fn(db):
        user = await db.get(User, user_id)
        for key, value in values.items():
            setattr(user, key, value)
    run(client, fn)


def make_admin(client) -> tuple[str, str]:
    token, user_id = register(client)
    set_user(client, user_id, role="admin")
    return token, user_id


def make_org(client, verified: bool = False) -> tuple[str, str, str]:
    token, user_id = register(client)
    set_user(client, user_id, email_verified=True)  # onboarding requires a verified email
    org_id = client.post(f"{API}/sources/onboarding", headers=h(token), json={"name": "Lagos Fund", "organisation_type": "foundation"}).json()["id"]

    async def fn(db):
        org = await db.get(Organisation, org_id)
        org.verified = verified
        org.status = "active"
        org.slug = f"lagos-fund-{org_id[:8]}"
    run(client, fn)
    return token, user_id, org_id


def make_opportunity(client, org_id: str | None = None, status: str = OpportunityStatus.PUBLISHED) -> Opportunity:
    async def fn(db):
        item = Opportunity(organisation_id=org_id, title="Lagos Research Fellowship", summary="A funded research fellowship for young Nigerians.", category="fellowship", location="Lagos", application_url="https://example.org/apply", source_url="https://example.org", status=status, published_at=datetime.now(timezone.utc))
        db.add(item)
        await db.flush()
        return item
    return run(client, fn)


def yt(seed: str = "") -> str:
    return f"https://www.youtube.com/watch?v={(uuid4().hex + seed)[:11]}"


# --- parsing and enrichment ----------------------------------------------------------------------

@pytest.mark.parametrize("url,provider,video_id,short", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube", "dQw4w9WgXcQ", False),
    ("https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=10s", "youtube", "dQw4w9WgXcQ", False),
    ("youtube.com/watch?v=dQw4w9WgXcQ", "youtube", "dQw4w9WgXcQ", False),
    ("https://youtu.be/dQw4w9WgXcQ?si=abc", "youtube", "dQw4w9WgXcQ", False),
    ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube", "dQw4w9WgXcQ", True),
    ("https://www.youtube.com/embed/dQw4w9WgXcQ", "youtube", "dQw4w9WgXcQ", False),
    ("https://www.youtube.com/live/dQw4w9WgXcQ?feature=share", "youtube", "dQw4w9WgXcQ", False),
    ("https://www.instagram.com/reel/C1a2B3c4D5e/", "instagram", "C1a2B3c4D5e", False),
    ("https://instagram.com/reels/C1a2B3c4D5e", "instagram", "C1a2B3c4D5e", False),
    ("https://www.instagram.com/p/C1a2B3c4D5e/?igsh=x", "instagram", "C1a2B3c4D5e", False),
])
def test_parse_video_url_accepts(url, provider, video_id, short) -> None:
    parsed = parse_video_url(url)
    assert (parsed.provider, parsed.video_id, parsed.is_short) == (provider, video_id, short)


@pytest.mark.parametrize("url", [
    "", "https://vimeo.com/123456", "https://www.youtube.com/watch?v=short", "https://www.youtube.com/watch?v=dQw4w9WgXc<",
    "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/channel/UCabcdefghijk", "javascript:alert(1)",
    "https://www.instagram.com/someuser/", "https://www.instagram.com/reel/../etc", "https://user:pass@youtube.com/watch?v=dQw4w9WgXcQ",
    "ftp://youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ extra",
])
def test_parse_video_url_rejects(url) -> None:
    with pytest.raises(ValueError):
        parse_video_url(url)


async def test_enrich_uses_oembed_and_orientation_defaults() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(oembed_handler)) as client:
        meta = await enrich(ParsedVideo("youtube", "dQw4w9WgXcQ", is_short=True), title=None, orientation=None, client=client)
        assert meta.title == "Fellowship explainer" and meta.orientation == "portrait"
        meta = await enrich(ParsedVideo("youtube", "dQw4w9WgXcQ"), title="Mine", orientation=None, client=client)
        assert meta.title == "Mine" and meta.orientation == "landscape"


async def test_enrich_survives_oembed_outage() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("down")
    async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
        meta = await enrich(ParsedVideo("youtube", "dQw4w9WgXcQ"), title="Given title", orientation="portrait", client=client)
    assert meta.thumbnail_url == "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"
    assert meta.orientation == "portrait"


def test_instagram_requires_title() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=True)
        url = f"https://www.instagram.com/reel/{uuid4().hex[:11]}/"
        assert client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": url}).status_code == 422
        response = client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": url, "title": "Campus tour"})
        assert response.status_code == 201
        body = response.json()
        assert body["provider"] == "instagram" and body["embed_url"] is None and body["orientation"] == "portrait"


# --- intake and moderation -----------------------------------------------------------------------

def test_verified_org_auto_publishes_unverified_goes_to_queue() -> None:
    with TestClient(app) as client:
        vtoken, _, verified_org = make_org(client, verified=True)
        utoken, _, unverified_org = make_org(client, verified=False)
        published = client.post(f"{API}/sources/{verified_org}/reels", headers=h(vtoken), json={"url": yt(), "tags": ["#Fellowships", "fellowships", "Tech"]})
        assert published.status_code == 201
        body = published.json()
        assert body["status"] == "published" and body["published_at"] and body["title"] == "Fellowship explainer"
        assert body["tags"] == ["Fellowships", "Tech"]
        assert body["embed_url"].startswith("https://www.youtube-nocookie.com/embed/")
        assert body["organisation"]["verified"] is True
        pending = client.post(f"{API}/sources/{unverified_org}/reels", headers=h(utoken), json={"url": yt()})
        assert pending.json()["status"] == "pending"
        assert client.get(f"{API}/reels/{pending.json()['id']}").status_code == 404
        assert client.get(f"{API}/reels/{body['id']}").status_code == 200

        admin_token, _ = make_admin(client)
        queue = client.get(f"{API}/admin/reels?status=pending", headers=h(admin_token)).json()
        assert pending.json()["id"] in [item["id"] for item in queue]
        rejected = client.post(f"{API}/admin/reels/{pending.json()['id']}/reject", headers=h(admin_token), json={"reason": "Off-topic video"})
        assert rejected.json()["status"] == "rejected" and rejected.json()["review_note"] == "Off-topic video"
        mine = client.get(f"{API}/sources/{unverified_org}/reels", headers=h(utoken)).json()
        assert mine[0]["review_note"] == "Off-topic video"
        approved = client.post(f"{API}/admin/reels/{pending.json()['id']}/approve", headers=h(admin_token))
        assert approved.json()["status"] == "published"
        assert client.get(f"{API}/reels/{pending.json()['id']}").status_code == 200


def test_intake_permissions_and_validation() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=True)
        _, _, other_org = make_org(client, verified=True)
        outsider, _ = register(client)
        assert client.post(f"{API}/sources/{org_id}/reels", json={"url": yt()}).status_code == 401
        assert client.post(f"{API}/sources/{org_id}/reels", headers=h(outsider), json={"url": yt()}).status_code == 403
        assert client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": "https://vimeo.com/1234"}).status_code == 422
        foreign = make_opportunity(client, other_org)
        assert client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": yt(), "opportunity_id": foreign.id}).status_code == 422
        own = make_opportunity(client, org_id)
        url = yt()
        linked = client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": url, "opportunity_id": own.id})
        assert linked.status_code == 201 and linked.json()["opportunity"]["id"] == own.id
        assert linked.json()["opportunity"]["share_code"] is None  # opening it goes through the quota
        assert client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": url}).status_code == 409
        # Other org cannot edit or delete this org's reel through its own path.
        assert client.patch(f"{API}/sources/{other_org}/reels/{linked.json()['id']}", headers=h(token), json={"title": "x y"}).status_code == 403
        assert client.post(f"{API}/admin/reels", headers=h(token), json={"url": yt()}).status_code == 403
        admin_token, _ = make_admin(client)
        admin_reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": yt(), "organisation_id": other_org, "opportunity_id": own.id})
        assert admin_reel.status_code == 201 and admin_reel.json()["status"] == "published"


def test_unverified_edit_returns_to_review_and_delete() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=False)
        admin_token, _ = make_admin(client)
        reel = client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": yt()}).json()
        client.post(f"{API}/admin/reels/{reel['id']}/approve", headers=h(admin_token))
        edited = client.patch(f"{API}/sources/{org_id}/reels/{reel['id']}", headers=h(token), json={"title": "New title", "caption": "Apply now"})
        assert edited.status_code == 200 and edited.json()["status"] == "pending" and edited.json()["title"] == "New title"
        assert client.delete(f"{API}/sources/{org_id}/reels/{reel['id']}", headers=h(token)).status_code == 204
        assert client.get(f"{API}/sources/{org_id}/reels", headers=h(token)).json() == []


def test_suspended_org_reels_hidden_and_cannot_post() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=True)
        reel = client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": yt()}).json()

        async def suspend(db):
            (await db.get(Organisation, org_id)).status = "suspended"
        run(client, suspend)
        assert client.get(f"{API}/reels/{reel['id']}").status_code == 404
        assert client.get(f"{API}/public/reels/{reel['share_code']}").status_code == 404
        assert reel["id"] not in [item["id"] for item in client.get(f"{API}/reels?limit=30", headers=h(token)).json()["items"]]
        assert client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": yt()}).status_code == 403


# --- feed ----------------------------------------------------------------------------------------

def test_feed_requires_sign_in_paginates_and_ranks() -> None:
    with TestClient(app) as client:
        admin_token, _ = make_admin(client)
        tag = "gender-equality"  # profile interests must be taxonomy slugs
        ids = []
        base = datetime.now(timezone.utc) + timedelta(days=365)  # newest reels in the shared test DB
        for index in range(5):
            reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": yt(str(index)), "title": f"Reel {index}", "tags": [tag] if index == 1 else []}).json()
            ids.append(reel["id"])

            async def stamp(db, reel_id=reel["id"], at=base + timedelta(minutes=index)):
                (await db.get(Reel, reel_id)).published_at = at
            run(client, stamp)
        newest_first = list(reversed(ids))
        assert client.get(f"{API}/reels").status_code == 401  # Reels are for signed-in Runners
        browser, _ = register(client)  # no interests, nothing watched: pure recency
        seen, cursor = [], None
        for _ in range(3):
            page = client.get(f"{API}/reels?limit=2" + (f"&cursor={cursor}" if cursor else ""), headers=h(browser)).json()
            seen += [item["id"] for item in page["items"]]
            cursor = page["next_cursor"]
        assert seen[:5] == newest_first
        assert client.get(f"{API}/reels?cursor=not-a-cursor", headers=h(browser)).status_code == 400

        token, _ = register(client)
        client.patch(f"{API}/me", headers=h(token), json={"interests": [tag]})
        watched = ids[4]
        client.post(f"{API}/reels/{watched}/watch", headers=h(token), json={"orientation": "portrait"})
        items, cursor = [], None
        while True:
            page = client.get(f"{API}/reels?limit=3" + (f"&cursor={cursor}" if cursor else ""), headers=h(token)).json()
            items += [item["id"] for item in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert len(items) == len(set(items))
        assert items[0] == ids[1]  # interest match, unwatched
        assert items.index(watched) > items.index(ids[0])  # watched sinks below every unwatched reel
        assert client.get(f"{API}/reels", headers=h("garbage")).status_code == 401


def test_refresh_token_is_not_accepted_as_optional_auth() -> None:
    with TestClient(app) as client:
        body = client.post(f"{API}/auth/register", json={"email": f"r-{uuid4()}@example.org", "full_name": "Ref Runner", "password": "password123", "accept_terms": True}).json()
        admin_token, _ = make_admin(client)
        reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": yt()}).json()
        # A refresh token is not an access token.
        assert client.post(f"{API}/reels/{reel['id']}/watch", headers=h(body["refresh_token"]), json={"orientation": "portrait"}).status_code == 401


# --- watch tracking ------------------------------------------------------------------------------

def _age_heartbeat(client, session_id: str, seconds: float) -> None:
    async def fn(db):
        session = await db.get(WatchSession, session_id)
        session.last_heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    run(client, fn)


def test_watch_session_heartbeat_rules() -> None:
    with TestClient(app) as client:
        admin_token, _ = make_admin(client)
        reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": yt()}).json()
        viewer, _ = register(client)
        other, _ = register(client)
        assert client.post(f"{API}/reels/{reel['id']}/watch", json={"orientation": "portrait"}).status_code == 401
        assert client.post(f"{API}/reels/{reel['id']}/watch", headers=h(anon=f"anon-{uuid4().hex}"), json={"orientation": "portrait"}).status_code == 401
        session_id = client.post(f"{API}/reels/{reel['id']}/watch", headers=h(viewer), json={"orientation": "landscape", "device": "android"}).json()["session_id"]
        beat = f"{API}/watch/{session_id}/heartbeat"
        first = client.post(beat, headers=h(viewer), json={"position": 1, "duration": 60, "playing": True})
        assert first.status_code == 200
        assert client.post(beat, headers=h(viewer), json={"position": 2, "duration": 60, "playing": True}).status_code == 429
        assert client.post(beat, headers=h(other), json={"position": 2, "duration": 60, "playing": True}).status_code == 404
        user_token, _ = register(client)
        assert client.post(beat, headers=h(user_token), json={"position": 2, "duration": 60, "playing": True}).status_code == 404
        _age_heartbeat(client, session_id, 5)
        assert client.post(beat, headers=h(viewer), json={"position": 80, "duration": 60, "playing": True}).status_code == 422
        ok = client.post(beat, headers=h(viewer), json={"position": 6, "duration": 60, "playing": True}).json()
        assert 4.5 <= ok["seconds_watched"] - first.json()["seconds_watched"] <= 6
        _age_heartbeat(client, session_id, 120)
        capped = client.post(beat, headers=h(viewer), json={"position": 20, "duration": 60, "playing": True}).json()
        assert capped["seconds_watched"] - ok["seconds_watched"] == pytest.approx(10, abs=0.1)
        _age_heartbeat(client, session_id, 5)
        paused = client.post(beat, headers=h(viewer), json={"position": 20, "duration": 60, "playing": False}).json()
        assert paused["seconds_watched"] == capped["seconds_watched"]
        _age_heartbeat(client, session_id, 5)
        done = client.post(beat, headers=h(viewer), json={"position": 55, "duration": 60, "playing": True}).json()
        assert done["completed"] is True
        # Watching now and stats
        assert client.get(f"{API}/reels/{reel['id']}").json()["stats"] == {"views": 1, "watchers_now": 1}
        # sendBeacon-style text/plain end with identity in the body.
        end = client.post(f"{API}/watch/{session_id}/end", content=json.dumps({"position": 58, "duration": 60, "access_token": viewer}), headers={"Content-Type": "text/plain"})
        assert end.status_code == 200 and end.json()["status"] == "ended"
        assert client.post(f"{API}/watch/{session_id}/end", content="{}", headers={"Content-Type": "text/plain"}).status_code == 401  # no token: not signed in
        assert client.post(f"{API}/watch/{session_id}/end", content="not json", headers=h(viewer)).status_code == 422
        assert client.post(f"{API}/watch/{session_id}/end", headers=h(viewer)).status_code == 200  # idempotent
        _age_heartbeat(client, session_id, 5)
        assert client.post(beat, headers=h(viewer), json={"position": 59, "duration": 60, "playing": True}).status_code == 409
        assert client.get(f"{API}/reels/{reel['id']}").json()["stats"]["watchers_now"] == 0


def test_signed_in_session_and_beacon_token() -> None:
    with TestClient(app) as client:
        admin_token, _ = make_admin(client)
        reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": yt()}).json()
        token, _ = register(client)
        session_id = client.post(f"{API}/reels/{reel['id']}/watch", headers=h(token), json={"orientation": "portrait"}).json()["session_id"]
        assert client.post(f"{API}/watch/{session_id}/heartbeat", json={"position": 1, "duration": 30, "playing": True}).status_code == 401
        assert client.post(f"{API}/watch/{session_id}/end", content="{}", headers={"Content-Type": "text/plain"}).status_code == 401
        assert client.post(f"{API}/watch/{session_id}/heartbeat", headers=h(token), json={"position": 1, "duration": 30, "playing": True}).status_code == 200
        end = client.post(f"{API}/watch/{session_id}/end", content=json.dumps({"access_token": token}), headers={"Content-Type": "text/plain"})
        assert end.status_code == 200


def test_instagram_open_external_counts_as_view_not_watch_time() -> None:
    with TestClient(app) as client:
        admin_token, _ = make_admin(client)
        reel = client.post(f"{API}/admin/reels", headers=h(admin_token), json={"url": f"https://www.instagram.com/reel/{uuid4().hex[:11]}/", "title": "IG reel"}).json()
        assert client.post(f"{API}/reels/{reel['id']}/open-external", headers=h(anon=f"anon-{uuid4().hex}")).status_code == 401
        viewer, _ = register(client)
        opened = client.post(f"{API}/reels/{reel['id']}/open-external", headers=h(viewer))
        assert opened.status_code == 201 and opened.json()["url"].startswith("https://www.instagram.com/reel/")
        stats = client.get(f"{API}/reels/{reel['id']}/viewers", headers=h(admin_token)).json()
        assert stats["views"] == 1 and stats["external_opens"] == 1 and stats["total_watch_seconds"] == 0 and stats["watchers_now"] == 0


# --- analytics -----------------------------------------------------------------------------------

def test_viewer_analytics_privacy() -> None:
    with TestClient(app) as client:
        org_token, _, org_id = make_org(client, verified=True)
        admin_token, _ = make_admin(client)
        reel = client.post(f"{API}/sources/{org_id}/reels", headers=h(org_token), json={"url": yt()}).json()
        runner_token, runner_id = register(client)
        staff_token, staff_id = make_admin(client)
        for token in (runner_token, staff_token):
            sid = client.post(f"{API}/reels/{reel['id']}/watch", headers=h(token), json={"orientation": "portrait"}).json()["session_id"]
            client.post(f"{API}/watch/{sid}/heartbeat", headers=h(token), json={"position": 3, "duration": 30, "playing": True})
        third_token, third_id = register(client)
        client.post(f"{API}/reels/{reel['id']}/watch", headers=h(third_token), json={"orientation": "portrait"})

        org_view = client.get(f"{API}/reels/{reel['id']}/viewers", headers=h(org_token)).json()
        assert org_view["views"] == 3 and org_view["unique_viewers"] == 3
        listed = {item["user_id"] for item in org_view["viewers"]}
        assert runner_id in listed and third_id in listed and staff_id not in listed
        admin_view = client.get(f"{API}/reels/{reel['id']}/viewers", headers=h(admin_token)).json()
        assert staff_id in {item["user_id"] for item in admin_view["viewers"]}
        assert client.get(f"{API}/reels/{reel['id']}/viewers", headers=h(runner_token)).status_code == 403
        analytics = client.get(f"{API}/sources/{org_id}/reels/analytics", headers=h(org_token)).json()
        assert analytics["totals"]["views"] == 3 and analytics["reels"][0]["reel_id"] == reel["id"]
        assert client.get(f"{API}/sources/{org_id}/reels/analytics", headers=h(runner_token)).status_code == 403

        item = make_opportunity(client, org_id)

        async def views(db):
            today = datetime.now(timezone.utc).date()
            db.add(OpportunityView(user_id=runner_id, opportunity_id=item.id, view_date=today, source="line"))
            db.add(OpportunityView(user_id=staff_id, opportunity_id=item.id, view_date=today, source="share"))
        run(client, views)
        org_opp = client.get(f"{API}/opportunities/{item.id}/viewers", headers=h(org_token)).json()
        assert org_opp["total_views"] == 2 and org_opp["unique_viewers"] == 2
        assert [viewer["user_id"] for viewer in org_opp["viewers"]] == [runner_id]
        assert org_opp["viewers"][0]["email"] is None and org_opp["viewers"][0]["sources"] == ["line"]
        admin_opp = client.get(f"{API}/opportunities/{item.id}/viewers", headers=h(admin_token)).json()
        assert all(viewer["email"] for viewer in admin_opp["viewers"]) and len(admin_opp["viewers"]) == 2
        assert client.get(f"{API}/opportunities/{item.id}/viewers", headers=h(runner_token)).status_code == 403

        live = client.get(f"{API}/admin/live", headers=h(admin_token)).json()
        assert reel["id"] in {entry["reel"]["id"] for entry in live["watching_now"]}
        assert item.id in {entry["opportunity"]["id"] for entry in live["viewing_now"]}
        assert client.get(f"{API}/admin/live", headers=h(org_token)).status_code == 403
