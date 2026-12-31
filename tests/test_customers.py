"""Admin → Customers metrics, list, detail and account actions; the Runner profile card."""
import struct
import zlib
from uuid import uuid4

from fastapi.testclient import TestClient
from helpers_runner import (
    add_views,
    install_quota,
    make_pro,
    register,
    relaxed_rate_limits,
    run_db,
    seed,
)
from sqlalchemy import update

from app.main import app
from app.models import RunnerProfile, User
from app.quota import lagos_today

__all__ = ["relaxed_rate_limits"]  # autouse fixture
API = "/api/v1"


def _admin(client) -> dict:
    headers, user_id = register(client, "Ada Admin")
    run_db(client, lambda db: db.execute(update(User).where(User.id == user_id).values(role="admin")))
    return headers


def _profile(client, user_id: str, location: str, interests: list[str]) -> None:
    run_db(client, lambda db: db.execute(update(RunnerProfile).where(RunnerProfile.user_id == user_id).values(
        nationality="Nigeria", location=location, interests=interests, skills=["Python"], completion_percent=80)))


def _png(size: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x10\x80\xf0" * size for _ in range(size))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_customer_metrics_list_and_detail(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        admin = _admin(client)
        token = "".join(chr(97 + int(c, 16)) for c in uuid4().hex[:8])  # letters only: names refuse digits
        ada_headers, ada = register(client, f"Ada {token}")
        _, bola = register(client, f"Bola {token}")
        _profile(client, ada, "Lagos, Nigeria", ["scholarship"])
        _profile(client, bola, "Accra", ["fellowship"])  # old-style bare value still counts
        make_pro(client, ada)
        [opp] = seed(client, [{"title": f"{token} fellowship", "category": "fellowship"}])
        add_views(client, ada, [opp], lagos_today())
        assert client.post(f"{API}/opportunities/{opp}/lock", headers=ada_headers).status_code == 201

        runner_headers, _ = register(client)
        assert client.get(f"{API}/admin/customers/metrics", headers=runner_headers).status_code == 403

        metrics = client.get(f"{API}/admin/customers/metrics", headers=admin).json()
        for key in ("total", "new_today", "active_today", "new_7d", "pro", "pro_percent", "verified_percent", "onboarded_percent", "suspended"):
            assert isinstance(metrics[key], int), key
        assert metrics["total"] >= 2 and metrics["new_today"] >= 2 and metrics["active_today"] >= 1 and metrics["pro"] >= 1
        assert len(metrics["signups_14d"]) == 14 and metrics["signups_14d"][-1]["date"] == lagos_today().isoformat()
        assert any(row["label"] == "Lagos, Nigeria" for row in metrics["top_regions"])
        assert any(row["label"] == "Nigeria" for row in metrics["top_countries"])
        assert {row["label"] for row in metrics["top_categories"]} >= {"Scholarships"} or metrics["top_categories"]

        page = client.get(f"{API}/admin/customers", params={"q": token, "page_size": 5}, headers=admin).json()
        assert page["total"] == 2 and page["pages"] == 1 and {item["id"] for item in page["items"]} == {ada, bola}
        row = next(item for item in page["items"] if item["id"] == ada)
        assert row["plan"] == "pro" and row["country"] == "Nigeria" and row["locks"] == 1 and row["last_active_at"]
        assert client.get(f"{API}/admin/customers", params={"q": token, "plan": "free"}, headers=admin).json()["total"] == 1
        assert client.get(f"{API}/admin/customers", params={"q": token, "country": "Nigeria"}, headers=admin).json()["total"] == 1
        paged = client.get(f"{API}/admin/customers", params={"q": token, "page_size": 5, "page": 2}, headers=admin).json()
        assert paged["items"] == [] and paged["page"] == 2

        detail = client.get(f"{API}/admin/customers/{ada}", headers=admin).json()
        assert detail["plan"]["name"] == "pro" and detail["stats"]["locked"] == 1 and detail["locks"][0]["id"] == opp
        assert detail["profile"]["location"] == "Lagos, Nigeria" and detail["recent_views"][0]["id"] == opp
        assert client.get(f"{API}/admin/customers/nope", headers=admin).status_code == 404


def test_suspend_reactivate_sign_out_and_delete(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        admin = _admin(client)
        headers, user_id = register(client)
        email = client.get(f"{API}/me", headers=headers).json()["email"]

        assert client.post(f"{API}/admin/customers/{user_id}/suspend", json={"reason": "Spam"}, headers=admin).status_code == 200
        assert client.get(f"{API}/me", headers=headers).status_code == 401  # signed out everywhere
        login = client.post(f"{API}/auth/login", json={"email": email, "password": "password123"})
        assert login.status_code == 403 and "suspended" in login.json()["detail"]
        assert client.post(f"{API}/auth/login", json={"email": email, "password": "wrong-password"}).status_code == 401
        assert client.get(f"{API}/admin/customers", params={"status": "suspended", "q": email}, headers=admin).json()["total"] == 1
        detail = client.get(f"{API}/admin/customers/{user_id}", headers=admin).json()
        assert detail["status"] == "suspended" and detail["suspended_reason"] == "Spam" and detail["history"][0]["action"] == "user.suspended"

        assert client.post(f"{API}/admin/customers/{user_id}/reactivate", headers=admin).status_code == 200
        token = client.post(f"{API}/auth/login", json={"email": email, "password": "password123"}).json()["access_token"]
        fresh = {"Authorization": f"Bearer {token}"}
        assert client.get(f"{API}/me", headers=fresh).status_code == 200
        assert client.post(f"{API}/admin/customers/{user_id}/sign-out", headers=admin).status_code == 200
        assert client.get(f"{API}/me", headers=fresh).status_code == 401

        assert client.post(f"{API}/admin/customers/{user_id}/delete", json={"confirm_email": "someone@else.com"}, headers=admin).status_code == 422
        assert client.post(f"{API}/admin/customers/{user_id}/delete", json={"confirm_email": email.upper()}, headers=admin).status_code == 200
        gone = client.get(f"{API}/admin/customers/{user_id}", headers=admin).json()
        assert gone["status"] == "deleted" and gone["email"].startswith("deleted-")
        assert client.post(f"{API}/admin/customers/{user_id}/suspend", json={"reason": "x" * 5}, headers=admin).status_code == 409
        assert client.post(f"{API}/auth/login", json={"email": email, "password": "password123"}).status_code == 401

        admin_id = client.get(f"{API}/me", headers=admin).json()["id"]
        assert client.post(f"{API}/admin/customers/{admin_id}/suspend", json={"reason": "nope"}, headers=admin).status_code == 404


def test_profile_card_bio_and_avatar(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        headers, _ = register(client, "Chi Runner")
        card = client.get(f"{API}/me/profile-card", headers=headers).json()
        assert card["full_name"] == "Chi Runner" and card["plan"] == "free" and card["stats"]["locked"] == 0 and card["avatar_url"] is None

        updated = client.patch(f"{API}/me/profile-card", json={"bio": "  Data   scientist\nin Lagos ", "full_name": "Chi Okafor"}, headers=headers).json()
        assert updated["bio"] == "Data scientist in Lagos" and updated["full_name"] == "Chi Okafor"
        assert client.patch(f"{API}/me/profile-card", json={"bio": "x" * 281}, headers=headers).status_code == 422
        assert client.get(f"{API}/me", headers=headers).json()["bio"] == "Data scientist in Lagos"

        assert client.post(f"{API}/me/avatar", files={"file": ("a.png", _png(40), "image/png")}, headers=headers).status_code == 422
        assert client.post(f"{API}/me/avatar", files={"file": ("a.txt", b"hello", "image/png")}, headers=headers).status_code == 415
        uploaded = client.post(f"{API}/me/avatar", files={"file": ("a.png", _png(200), "image/png")}, headers=headers)
        assert uploaded.status_code == 200, uploaded.text
        assert uploaded.json()["has_uploaded_avatar"] is True and uploaded.json()["avatar_url"]
        assert client.get(f"{API}/me", headers=headers).json()["avatar_url"] == uploaded.json()["avatar_url"]
        served = client.get("/api/v1" + uploaded.json()["avatar_url"].split("/api/v1", 1)[1])
        assert served.status_code == 200 and served.headers["content-type"].startswith("image/")
        removed = client.delete(f"{API}/me/avatar", headers=headers).json()
        assert removed["has_uploaded_avatar"] is False and removed["avatar_url"] is None
