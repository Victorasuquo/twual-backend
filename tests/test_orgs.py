"""Organisations: onboarding, profile, uploads, members, verification inheritance, admin review."""

import os
import sqlite3
import struct
import zlib
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.images import header_dimensions, sniff_format
from app.main import app

DB_PATH = os.environ["DATABASE_URL"].split("///", 1)[1]
API = "/api/v1"

OPPORTUNITY = {"title": "Funded Research Fellowship", "summary": "A fully funded research fellowship for early-career researchers.", "category": "Fellowship", "location": "Lagos", "application_url": "https://example.edu/apply", "source_url": "https://example.edu/fellowship", "benefits": ["Stipend"], "eligibility": {}}


def sql(query: str, params: tuple = ()) -> list[tuple]:
    connection = sqlite3.connect(DB_PATH)
    try:
        rows = connection.execute(query, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def register(client: TestClient, *, domain: str = "example.edu", verified: bool = True, role: str | None = None, email: str | None = None) -> dict:
    email = email or f"user-{uuid4().hex[:10]}@{domain}"
    response = client.post(f"{API}/auth/register", json={"email": email, "full_name": "Ada Source", "password": "password123", "accept_terms": True})
    assert response.status_code == 201, response.text
    token = response.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    user_id = client.get(f"{API}/me", headers=headers).json()["id"]
    sql("UPDATE users SET email_verified = ? WHERE id = ?", (1 if verified else 0, user_id))
    if role:
        sql("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    return {"id": user_id, "email": email, "headers": headers}


def role_of(user_id: str) -> str:
    return sql("SELECT role FROM users WHERE id = ?", (user_id,))[0][0]


def create_org(client: TestClient, owner: dict, name: str = "Example University") -> dict:
    response = client.post(f"{API}/sources/onboarding", json={"name": name, "organisation_type": "university", "website": "https://example.edu"}, headers=owner["headers"])
    assert response.status_code == 201, response.text
    return response.json()


def png(width: int, height: int, rgb: bytes = b"\x10\x80\xf0") -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + rgb * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    """These tests make many requests from one client IP; rate limiting is tested elsewhere."""
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


@pytest.fixture
def dev_tokens(monkeypatch):
    monkeypatch.setattr(get_settings(), "expose_dev_tokens", True)


def test_onboarding_rules() -> None:
    with TestClient(app) as client:
        unverified = register(client, verified=False)
        assert client.post(f"{API}/sources/onboarding", json={"name": "Nope Org", "organisation_type": "ngo"}, headers=unverified["headers"]).status_code == 403
        gmail = register(client, domain="gmail.com")
        assert client.post(f"{API}/sources/onboarding", json={"name": "Nope Org", "organisation_type": "ngo"}, headers=gmail["headers"]).status_code == 422
        admin = register(client, domain="gmail.com", role="admin")
        assert client.post(f"{API}/sources/onboarding", json={"name": "Staff Org", "organisation_type": "ngo"}, headers=admin["headers"]).status_code == 201
        assert role_of(admin["id"]) == "admin"  # never demoted

        owner = register(client)
        first = create_org(client, owner, "Same Name Foundation")
        second = create_org(client, owner, "Same Name Foundation")
        assert role_of(owner["id"]) == "source"
        assert first["status"] == "pending" and first["verified"] is False and first["role"] == "owner"
        assert first["slug"] == "same-name-foundation" or first["slug"].startswith("same-name-foundation")
        assert first["slug"] != second["slug"]
        for key in ("id", "slug", "name", "organisation_type", "description", "website", "country", "contact_email", "socials", "logo_url", "banner_url", "verified", "verification_tier", "status", "verified_at", "created_at"):
            assert key in first
        mine = client.get(f"{API}/sources/mine", headers=owner["headers"]).json()
        assert {item["id"] for item in mine} >= {first["id"], second["id"]}


def test_profile_update_validation() -> None:
    with TestClient(app) as client:
        owner = register(client)
        org = create_org(client, owner, f"Profile Org {uuid4().hex[:6]}")
        url = f"{API}/sources/{org['id']}"
        ok = client.patch(url, json={"description": "We fund students.", "country": "Nigeria", "contact_email": "Info@Example.edu", "socials": {"linkedin": "https://linkedin.com/company/x", "x": "https://x.com/x"}, "slug": f"profile-{uuid4().hex[:8]}"}, headers=owner["headers"])
        assert ok.status_code == 200, ok.text
        assert ok.json()["contact_email"] == "info@example.edu"
        assert ok.json()["socials"]["linkedin"].startswith("https://linkedin.com")
        assert client.patch(url, json={"socials": {"tiktok": "https://tiktok.com/@x"}}, headers=owner["headers"]).status_code == 422
        assert client.patch(url, json={"socials": {"x": "javascript:alert(1)"}}, headers=owner["headers"]).status_code == 422
        assert client.patch(url, json={"socials": {"x": "not a url"}}, headers=owner["headers"]).status_code == 422
        assert client.patch(url, json={"website": "ftp://example.edu"}, headers=owner["headers"]).status_code == 422
        assert client.patch(url, json={"description": "x" * 2001}, headers=owner["headers"]).status_code == 422
        assert client.patch(url, json={"slug": "Bad Slug"}, headers=owner["headers"]).status_code == 422
        assert client.patch(url, json={"slug": "admin"}, headers=owner["headers"]).status_code == 409
        other = create_org(client, owner, f"Other Org {uuid4().hex[:6]}")
        assert client.patch(url, json={"slug": other["slug"]}, headers=owner["headers"]).status_code == 409
        assert client.patch(url, json={"verified": True}, headers=owner["headers"]).status_code == 422  # not editable
        stranger = register(client)
        assert client.patch(url, json={"description": "hijack"}, headers=stranger["headers"]).status_code == 403


def test_image_header_parsing() -> None:
    image = png(300, 200)
    assert sniff_format(image) == "png"
    assert header_dimensions(image, "png") == (300, 200)
    assert sniff_format(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>") is None
    jpeg = b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9 + b"\xff\xc0" + struct.pack(">HBHH", 17, 8, 480, 640) + b"\x03" + b"\x00" * 9
    assert sniff_format(jpeg) == "jpeg" and header_dimensions(jpeg, "jpeg") == (640, 480)
    vp8x = b"RIFF" + struct.pack("<I", 30) + b"WEBP" + b"VP8X" + struct.pack("<I", 10) + b"\x00" * 4 + (1599).to_bytes(3, "little") + (399).to_bytes(3, "little")
    assert sniff_format(vp8x) == "webp" and header_dimensions(vp8x, "webp") == (1600, 400)
    assert sniff_format(b"GIF89a" + b"\x00" * 20) is None


def test_logo_and_banner_uploads() -> None:
    with TestClient(app) as client:
        owner = register(client)
        org = create_org(client, owner, f"Upload Org {uuid4().hex[:6]}")
        base = f"{API}/sources/{org['id']}"
        svg = b"<?xml version='1.0'?><svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
        assert client.post(f"{base}/logo", files={"file": ("logo.png", svg, "image/png")}, headers=owner["headers"]).status_code == 415
        assert client.post(f"{base}/logo", files={"file": ("tiny.png", png(64, 64), "image/png")}, headers=owner["headers"]).status_code == 422
        huge = png(200, 200) + b"\x00" * (5 * 1024 * 1024)
        assert client.post(f"{base}/logo", files={"file": ("huge.png", huge, "image/png")}, headers=owner["headers"]).status_code == 413
        assert client.post(f"{base}/banner", files={"file": ("small.png", png(800, 300), "image/png")}, headers=owner["headers"]).status_code == 422

        logo = client.post(f"{base}/logo", files={"file": ("logo.svg", png(256, 256), "image/svg+xml")}, headers=owner["headers"])
        assert logo.status_code == 200, logo.text
        logo_url = logo.json()["logo_url"]
        assert "/public/media/orgs/" in logo_url
        served = client.get(logo_url[logo_url.index("/api/v1"):])
        assert served.status_code == 200
        assert served.headers["content-type"] in {"image/webp", "image/png"}
        assert "immutable" in served.headers["cache-control"]

        second = client.post(f"{base}/logo", files={"file": ("logo2.png", png(300, 300, b"\xf0\x20\x10"), "image/png")}, headers=owner["headers"]).json()["logo_url"]
        assert second != logo_url  # content-hash versioned key

        banner = client.post(f"{base}/banner", files={"file": ("banner.png", png(1300, 320), "image/png")}, headers=owner["headers"])
        assert banner.status_code == 200 and banner.json()["banner_url"]

        editor = register(client)
        assert client.post(f"{base}/logo", files={"file": ("logo.png", png(256, 256), "image/png")}, headers=editor["headers"]).status_code == 403

        for bad in ("../twual.db", "users/x/resume.pdf", "orgs/../../twual.db", "orgs/x/secret.pdf"):
            assert client.get(f"{API}/public/media/{bad}").status_code == 404


def test_members_invite_accept_and_last_owner(dev_tokens) -> None:
    with TestClient(app) as client:
        owner = register(client)
        org = create_org(client, owner, f"Team Org {uuid4().hex[:6]}")
        base = f"{API}/sources/{org['id']}"
        admin_email = f"admin-{uuid4().hex[:8]}@example.edu"
        invite = client.post(f"{base}/members/invite", json={"email": admin_email, "role": "admin"}, headers=owner["headers"])
        assert invite.status_code == 201, invite.text
        body = invite.json()
        assert body["invite_token"] and body["role"] == "admin"
        deliveries = sql("SELECT template, recipient FROM email_deliveries WHERE recipient = ?", (admin_email,))
        assert ("source_invite", admin_email) in deliveries

        preview = client.get(f"{API}/sources/invitations/{body['id']}", params={"token": body["invite_token"]})
        assert preview.status_code == 200 and preview.json()["organisation"]["id"] == org["id"]
        assert client.get(f"{API}/sources/invitations/{body['id']}", params={"token": "wrong-token-value"}).status_code == 404

        intruder = register(client)
        assert client.post(f"{API}/sources/invitations/{body['id']}/accept", json={"token": body["invite_token"]}, headers=intruder["headers"]).status_code == 400
        invitee = register(client, email=admin_email, verified=False)
        assert client.post(f"{API}/sources/invitations/{body['id']}/accept", json={"token": "x" * 20}, headers=invitee["headers"]).status_code == 400
        accepted = client.post(f"{API}/sources/invitations/{body['id']}/accept", json={"token": body["invite_token"]}, headers=invitee["headers"])
        assert accepted.status_code == 200, accepted.text
        assert role_of(invitee["id"]) == "source"
        assert client.post(f"{API}/sources/invitations/{body['id']}/accept", json={"token": body["invite_token"]}, headers=invitee["headers"]).status_code == 400

        # An org admin cannot invite or create owners, nor remove the owner.
        assert client.post(f"{base}/members/invite", json={"email": "boss@example.edu", "role": "owner"}, headers=invitee["headers"]).status_code == 403
        assert client.post(f"{base}/members/invite", json={"email": "ed@example.edu", "role": "editor"}, headers=invitee["headers"]).status_code == 201
        assert client.patch(f"{base}/members/{invitee['id']}", json={"role": "owner"}, headers=invitee["headers"]).status_code == 403
        assert client.delete(f"{base}/members/{owner['id']}", headers=invitee["headers"]).status_code == 403
        assert client.post(f"{base}/members/invite", json={"email": admin_email, "role": "editor"}, headers=owner["headers"]).status_code == 409

        members = client.get(f"{base}/members", headers=owner["headers"]).json()
        assert {m["role"] for m in members} == {"owner", "admin"}
        pending = client.get(f"{base}/invitations", headers=owner["headers"]).json()
        assert [p["email"] for p in pending] == ["ed@example.edu"]
        assert client.delete(f"{base}/invitations/{pending[0]['id']}", headers=owner["headers"]).status_code == 204

        # The last owner is protected.
        assert client.patch(f"{base}/members/{owner['id']}", json={"role": "editor"}, headers=owner["headers"]).status_code == 409
        assert client.delete(f"{base}/members/{owner['id']}", headers=owner["headers"]).status_code == 409
        assert client.patch(f"{base}/members/{invitee['id']}", json={"role": "owner"}, headers=owner["headers"]).status_code == 200
        assert client.patch(f"{base}/members/{owner['id']}", json={"role": "editor"}, headers=owner["headers"]).status_code == 200
        assert client.delete(f"{base}/members/{invitee['id']}", headers=invitee["headers"]).status_code == 409  # now the last owner


def insert_reel(org_id: str, status: str) -> str:
    reel_id = str(uuid4())
    sql("INSERT INTO reels (id, organisation_id, provider, provider_video_id, source_url, orientation, title, tags, status, share_code) VALUES (?, ?, 'youtube', 'abc123', 'https://youtube.com/shorts/abc123', 'portrait', 'Reel', '[]', ?, ?)", (reel_id, org_id, status, uuid4().hex[:8]))
    return reel_id


def opportunity_status(opportunity_id: str) -> tuple:
    return sql("SELECT status, verification_label, published_at FROM opportunities WHERE id = ?", (opportunity_id,))[0]


def reel_status(reel_id: str) -> str:
    return sql("SELECT status FROM reels WHERE id = ?", (reel_id,))[0][0]


def test_verification_inheritance_suspend_and_reinstate() -> None:
    with TestClient(app) as client:
        owner = register(client)
        admin = register(client, role="admin")
        org = create_org(client, owner, f"Inherit Org {uuid4().hex[:6]}")
        base = f"{API}/sources/{org['id']}"
        draft = client.post(f"{base}/opportunities", json=OPPORTUNITY, headers=owner["headers"]).json()
        submitted = client.post(f"{base}/opportunities/{draft['id']}/submit", headers=owner["headers"])
        assert submitted.status_code == 200 and submitted.json()["status"] == "pending_review"
        reel = insert_reel(org["id"], "pending")

        assert client.post(f"{API}/admin/organisations/{org['id']}/verify", headers=owner["headers"]).status_code == 403
        verified = client.post(f"{API}/admin/organisations/{org['id']}/verify", headers=admin["headers"])
        assert verified.status_code == 200, verified.text
        body = verified.json()
        assert body["verified"] is True and body["status"] == "active" and body["verification_tier"] == "verified" and body["verified_at"]
        status, label, published_at = opportunity_status(draft["id"])
        assert (status, label) == ("published", "Verified Source") and published_at
        assert reel_status(reel) == "published"
        assert sql("SELECT template FROM email_deliveries WHERE recipient = ? AND template = 'org_verified'", (owner["email"],))
        assert sql("SELECT action FROM audit_logs WHERE entity_id = ? AND action = 'organisation.verified'", (org["id"],))

        second = client.post(f"{base}/opportunities", json={**OPPORTUNITY, "title": "Second Funded Fellowship"}, headers=owner["headers"]).json()
        instant = client.post(f"{base}/opportunities/{second['id']}/submit", headers=owner["headers"]).json()
        assert instant["status"] == "published" and instant["verification_label"] == "Verified Source"

        suspended = client.post(f"{API}/admin/organisations/{org['id']}/suspend", json={"reason": "Fraud report under review"}, headers=admin["headers"])
        assert suspended.status_code == 200 and suspended.json()["status"] == "suspended"
        assert opportunity_status(draft["id"])[0] == "paused" and opportunity_status(second["id"])[0] == "paused"
        assert reel_status(reel) == "rejected"
        third = client.post(f"{base}/opportunities", json=OPPORTUNITY, headers=owner["headers"])
        assert third.status_code == 403

        reinstated = client.post(f"{API}/admin/organisations/{org['id']}/reinstate", headers=admin["headers"])
        assert reinstated.status_code == 200 and reinstated.json()["status"] == "active"
        assert opportunity_status(draft["id"])[0] == "published" and reel_status(reel) == "published"
        actions = {row[0] for row in sql("SELECT action FROM audit_logs WHERE entity_id = ?", (org["id"],))}
        assert {"organisation.verified", "organisation.suspended", "organisation.reinstated"} <= actions


def test_reject_and_legacy_alias() -> None:
    with TestClient(app) as client:
        owner = register(client)
        admin = register(client, role="admin")
        org = create_org(client, owner, f"Reject Org {uuid4().hex[:6]}")
        assert client.post(f"{API}/admin/organisations/{org['id']}/reject", json={}, headers=admin["headers"]).status_code == 422
        rejected = client.post(f"{API}/admin/organisations/{org['id']}/reject", json={"reason": "Could not confirm the institution"}, headers=admin["headers"])
        assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
        assert sql("SELECT template FROM email_deliveries WHERE recipient = ? AND template = 'org_rejected'", (owner["email"],))
        draft = client.post(f"{API}/sources/{org['id']}/opportunities", json=OPPORTUNITY, headers=owner["headers"])
        assert draft.status_code == 403

        other = create_org(client, owner, f"Alias Org {uuid4().hex[:6]}")
        alias = client.post(f"{API}/admin/sources/{other['id']}/verify", json={"decision": "approve"}, headers=admin["headers"])
        assert alias.status_code == 200 and alias.json()["status"] == "approved" and alias.json()["verified"] is True


def test_admin_opportunity_review_and_sponsored() -> None:
    with TestClient(app) as client:
        owner = register(client)
        admin = register(client, role="admin")
        org = create_org(client, owner, f"Review Org {uuid4().hex[:6]}")
        base = f"{API}/sources/{org['id']}"
        first = client.post(f"{base}/opportunities", json=OPPORTUNITY, headers=owner["headers"]).json()
        client.post(f"{base}/opportunities/{first['id']}/submit", headers=owner["headers"])
        assert first["id"] in {item["id"] for item in client.get(f"{API}/admin/reviews", headers=admin["headers"]).json()["items"]}
        assert client.post(f"{API}/admin/opportunities/{first['id']}/reject", json={"reason": "x"}, headers=admin["headers"]).status_code == 422
        rejected = client.post(f"{API}/admin/opportunities/{first['id']}/reject", json={"reason": "The application link is broken"}, headers=admin["headers"])
        assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
        assert sql("SELECT template FROM email_deliveries WHERE recipient = ? AND template = 'opportunity_rejected'", (owner["email"],))
        resubmitted = client.post(f"{base}/opportunities/{first['id']}/submit", headers=owner["headers"])
        assert resubmitted.status_code == 200, resubmitted.text
        assert resubmitted.json()["status"] == "pending_review"
        approved = client.post(f"{API}/admin/opportunities/{first['id']}/approve", headers=admin["headers"])
        assert approved.status_code == 200 and approved.json()["status"] == "published"
        assert opportunity_status(first["id"])[2] is not None
        assert sql("SELECT template FROM email_deliveries WHERE recipient = ? AND template = 'opportunity_approved'", (owner["email"],))
        assert client.post(f"{API}/admin/opportunities/{first['id']}/sponsored", json={"sponsored": True}, headers=owner["headers"]).status_code == 403
        sponsored = client.post(f"{API}/admin/opportunities/{first['id']}/sponsored", json={"sponsored": True}, headers=admin["headers"])
        assert sponsored.json() == {"id": first["id"], "sponsored": True}


def test_admin_created_organisation_and_queue(dev_tokens) -> None:
    with TestClient(app) as client:
        admin = register(client, role="admin")
        owner_email = f"director-{uuid4().hex[:8]}@foundation.org"
        created = client.post(f"{API}/admin/organisations", json={"name": "Big Foundation", "organisation_type": "foundation", "website": "https://www.foundation.org", "owner_email": owner_email}, headers=admin["headers"])
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["invitation"]["role"] == "owner" and body["invitation"]["invite_token"]
        assert body["domain_match"] is True and body["counts"] == {"opportunities": 0, "published": 0, "reels": 0}
        assert sql("SELECT template FROM email_deliveries WHERE recipient = ? AND template = 'source_invite'", (owner_email,))

        owner = register(client, email=owner_email)
        accepted = client.post(f"{API}/sources/invitations/{body['invitation']['id']}/accept", json={"token": body["invitation"]["invite_token"]}, headers=owner["headers"])
        assert accepted.status_code == 200 and accepted.json()["role"] == "owner"

        queue_response = client.get(f"{API}/admin/organisations", params={"status": "pending"}, headers=admin["headers"])
        assert queue_response.status_code == 200, queue_response.text
        queue = queue_response.json()
        item = next(entry for entry in queue if entry["id"] == body["id"])
        assert item["members"][0]["email"] == owner_email and item["members"][0]["role"] == "owner"
        assert isinstance(item["evidence"], list)
        assert client.get(f"{API}/admin/organisations", params={"status": "bogus"}, headers=admin["headers"]).status_code == 422
        assert client.get(f"{API}/admin/organisations", headers=owner["headers"]).status_code == 403


def test_collections_admin_and_public() -> None:
    with TestClient(app) as client:
        owner = register(client)
        admin = register(client, role="admin")
        org = create_org(client, owner, f"Collect Org {uuid4().hex[:6]}")
        client.post(f"{API}/admin/organisations/{org['id']}/verify", headers=admin["headers"])
        base = f"{API}/sources/{org['id']}"
        ids = []
        for index in range(3):
            item = client.post(f"{base}/opportunities", json={**OPPORTUNITY, "title": f"Collected Fellowship {index}"}, headers=owner["headers"]).json()
            client.post(f"{base}/opportunities/{item['id']}/submit", headers=owner["headers"])
            ids.append(item["id"])
        slug = f"weekly-{uuid4().hex[:8]}"
        created = client.post(f"{API}/admin/collections", json={"title": "Top picks this week", "slug": slug, "kind": "weekly_top", "opportunity_ids": ids[:2]}, headers=admin["headers"])
        assert created.status_code == 201, created.text
        collection = created.json()
        assert [item["id"] for item in collection["items"]] == ids[:2]
        assert client.post(f"{API}/admin/collections", json={"title": "Dup", "slug": slug}, headers=admin["headers"]).status_code == 409
        assert client.put(f"{API}/admin/collections/{collection['id']}/items", json={"opportunity_ids": [str(uuid4())]}, headers=admin["headers"]).status_code == 422
        assert client.get(f"{API}/collections/{slug}").status_code == 404  # unpublished

        reordered = client.put(f"{API}/admin/collections/{collection['id']}/items", json={"opportunity_ids": [ids[2], ids[0]]}, headers=admin["headers"]).json()
        assert [item["id"] for item in reordered["items"]] == [ids[2], ids[0]]
        client.patch(f"{API}/admin/collections/{collection['id']}", json={"published": True}, headers=admin["headers"])
        public = client.get(f"{API}/collections/{slug}")
        assert public.status_code == 200
        items = public.json()["items"]
        assert [item["id"] for item in items] == [ids[2], ids[0]]
        assert all(item["locked"] and item["application_url"] is None for item in items)  # anonymous: teaser only
        listed = client.get(f"{API}/collections", params={"kind": "weekly_top"}).json()
        assert slug in {entry["slug"] for entry in listed}
        runner = register(client)
        signed_in = client.get(f"{API}/collections/{slug}", headers=runner["headers"]).json()["items"]
        assert all(item["locked"] for item in signed_in)  # browsing never spends quota

        client.patch(f"{API}/admin/collections/{collection['id']}", json={"ends_at": "2000-01-01T00:00:00Z", "starts_at": "1999-01-01T00:00:00Z"}, headers=admin["headers"])
        assert client.get(f"{API}/collections/{slug}").status_code == 404  # outside its window
        assert client.delete(f"{API}/admin/collections/{collection['id']}", headers=admin["headers"]).status_code == 204
        assert client.get(f"{API}/admin/collections", headers=runner["headers"]).status_code == 403


def test_pillow_reencodes_to_webp_without_exif() -> None:
    pil = pytest.importorskip("PIL.Image")
    import io

    from app.images import process_image

    source = pil.new("RGB", (900, 600), (200, 30, 30))
    exif = pil.Exif()
    exif[0x010F] = "SecretCameraMaker"
    buffer = io.BytesIO()
    source.save(buffer, format="JPEG", exif=exif.tobytes())
    logo = process_image(buffer.getvalue(), "logo")
    assert logo.content_type == "image/webp" and (logo.width, logo.height) == (512, 512)
    assert b"SecretCameraMaker" not in logo.content
    with pil.open(io.BytesIO(logo.content)) as reopened:
        assert reopened.format == "WEBP" and reopened.size == (512, 512)
        assert not reopened.info.get("exif")
    wide = io.BytesIO()
    pil.new("RGB", (2000, 600), (0, 0, 0)).save(wide, format="PNG")
    banner = process_image(wide.getvalue(), "banner")
    assert (banner.width, banner.height) == (1600, 400)
