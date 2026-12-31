"""The free daily quota on the Line: 5 distinct opportunities per Lagos day, Pro unlimited."""

from datetime import datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
from helpers_runner import add_views, install_quota, make_pro, register, relaxed_rate_limits, seed

from app import quota
from app.main import app

__all__ = ["relaxed_rate_limits"]  # autouse fixture

FULL_ONLY_KEYS = {"summary", "application_url", "source_url", "eligibility", "share_code"}


def _seed_batch(client, count: int) -> tuple[str, list[str]]:
    token = f"qz{uuid4().hex[:10]}"
    ids = seed(client, [{"title": f"Quota {token} fellowship number {index}", "category": "Fellowship"} for index in range(count)], {"name": "Quota Foundation", "verified": True})
    return token, ids


def test_sixth_distinct_opportunity_is_a_teaser(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        headers, _ = register(client)
        token, _ids = _seed_batch(client, 7)
        response = client.get(f"/api/v1/line?search={token}&limit=10", headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"items", "quota", "next_offset"}
        assert body["next_offset"] is None
        full = [item for item in body["items"] if not item["locked"]]
        teasers = [item for item in body["items"] if item["locked"]]
        assert len(full) == 5 and len(teasers) == 2
        assert body["quota"]["plan"] == "free" and body["quota"]["used"] == 5 and body["quota"]["remaining"] == 0
        for teaser in teasers:
            assert not FULL_ONLY_KEYS & set(teaser), teaser
            assert teaser["title_hint"].endswith("…") and teaser["title_hint"].count(" ") == 1
            assert teaser["organisation"] == {"name": "Quota Foundation", "logo_url": None}
            assert teaser["category"] == "Fellowship" and "deadline" in teaser
        assert full[0]["organisation"]["name"] == "Quota Foundation" and full[0]["source"]["name"] == "Quota Foundation"

        # Re-viewing today's admitted items still works; the locked ones are paywalled everywhere.
        assert client.get(f"/api/v1/line/{full[0]['id']}", headers=headers).status_code == 200
        again = client.get(f"/api/v1/line?search={token}&limit=10", headers=headers).json()
        assert sum(not item["locked"] for item in again["items"]) == 5
        locked_id = teasers[0]["id"]
        for path in (f"/api/v1/line/{locked_id}", f"/api/v1/line/{locked_id}/eligibility", f"/api/v1/line/{locked_id}/media"):
            denied = client.get(path, headers=headers)
            assert denied.status_code == 402, path
            assert denied.json()["quota"]["remaining"] == 0 and denied.json()["detail"]

        # Lock and Move need an earlier admission.
        assert client.post(f"/api/v1/opportunities/{locked_id}/lock", headers=headers).status_code == 402
        assert client.post(f"/api/v1/opportunities/{locked_id}/move", headers=headers, json={"status": "planned"}).status_code == 402
        assert client.post(f"/api/v1/opportunities/{full[1]['id']}/lock", headers=headers).status_code == 201
        assert client.post(f"/api/v1/opportunities/{full[1]['id']}/lock", headers=headers).status_code == 201  # idempotent
        locker = client.get("/api/v1/locker", headers=headers).json()
        assert [item["id"] for item in locker["items"]] == [full[1]["id"]]


def test_new_lagos_day_resets_and_earlier_views_still_allow_locking(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        headers, user_id = register(client)
        token, ids = _seed_batch(client, 8)
        yesterday = datetime.now(quota.LAGOS).date() - timedelta(days=1)
        add_views(client, user_id, ids[:5], yesterday)  # yesterday's quota fully used

        body = client.get(f"/api/v1/line?search={token}&limit=10", headers=headers).json()
        assert sum(not item["locked"] for item in body["items"]) == 5
        assert body["quota"]["used"] == 5

        # Something admitted yesterday but locked today can still be Locked and Moved.
        teaser_ids = {item["id"] for item in body["items"] if item["locked"]}
        earlier = next(opportunity_id for opportunity_id in ids[:5] if opportunity_id in teaser_ids)
        assert client.post(f"/api/v1/opportunities/{earlier}/lock", headers=headers).status_code == 201
        assert client.post(f"/api/v1/opportunities/{earlier}/move", headers=headers, json={"status": "started"}).status_code == 200


def test_pro_runner_is_unlimited(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        headers, user_id = register(client)
        make_pro(client, user_id)
        token, ids = _seed_batch(client, 7)
        body = client.get(f"/api/v1/line?search={token}&limit=10", headers=headers).json()
        assert all(not item["locked"] for item in body["items"]) and len(body["items"]) == 7
        assert body["quota"]["plan"] == "pro" and body["quota"]["limit"] is None
        assert client.get(f"/api/v1/line/{ids[6]}", headers=headers).status_code == 200


def test_pagination_returns_next_offset(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        headers, user_id = register(client)
        make_pro(client, user_id)
        token, _ids = _seed_batch(client, 5)
        first = client.get(f"/api/v1/line?search={token}&limit=3", headers=headers).json()
        assert len(first["items"]) == 3 and first["next_offset"] == 3
        second = client.get(f"/api/v1/line?search={token}&limit=3&offset=3", headers=headers).json()
        assert len(second["items"]) == 2 and second["next_offset"] is None
        assert not {item["id"] for item in first["items"]} & {item["id"] for item in second["items"]}


def test_line_requires_authentication() -> None:
    with TestClient(app) as client:
        assert client.get("/api/v1/line").status_code == 401
