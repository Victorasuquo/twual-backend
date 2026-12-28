"""Runner flows: SQL feed filters, scoring, eligibility, profile updates, Trail history, export and delete."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from helpers_runner import install_quota, make_pro, register, relaxed_rate_limits, seed

from app.main import app

__all__ = ["relaxed_rate_limits"]  # autouse fixture


def _pro_runner(client, monkeypatch, **profile) -> dict:
    install_quota(monkeypatch)
    headers, user_id = register(client)
    make_pro(client, user_id)
    if profile:
        assert client.patch("/api/v1/me", headers=headers, json=profile).status_code == 200
    return headers


def test_feed_hides_expired_unpublished_and_suspended_and_normalises_categories(monkeypatch) -> None:
    with TestClient(app) as client:
        headers = _pro_runner(client, monkeypatch)
        token = f"fd{uuid4().hex[:10]}"
        visible = seed(client, [{"title": f"{token} open role", "category": "Jobs"}, {"title": f"{token} no deadline", "category": "Job", "deadline": None}])
        seed(client, [
            {"title": f"{token} expired", "category": "Job", "deadline": datetime.now(timezone.utc) - timedelta(days=1)},
            {"title": f"{token} draft", "category": "Job", "status": "draft"},
        ])
        seed(client, [{"title": f"{token} suspended org", "category": "Job"}], {"name": "Gone Org", "status": "suspended"})
        items = client.get(f"/api/v1/line?search={token}", headers=headers).json()["items"]
        assert {item["id"] for item in items} == set(visible)
        by_category = client.get(f"/api/v1/line?search={token}&category=job", headers=headers).json()["items"]
        assert {item["id"] for item in by_category} == set(visible)
        assert client.get(f"/api/v1/line?search={token}&category=scholarship", headers=headers).json()["items"] == []
        assert client.get(f"/api/v1/line?search={token}%25", headers=headers).json()["items"] == []  # LIKE wildcards are escaped
        first = items[0]
        assert first["share_code"] and first["sponsored"] is False and first["published_at"]
        assert first["organisation"] is None and first["source"]["name"] == "Twual Source"


def test_detail_scores_the_single_item_and_list_eligibility_matches(monkeypatch) -> None:
    with TestClient(app) as client:
        headers = _pro_runner(client, monkeypatch, nationality="Nigerian", location="Uyo", career_stage="Undergraduate", interests=["Scholarship", "Data Science"], skills=["Python"])
        token = f"el{uuid4().hex[:10]}"
        open_id, closed_id = seed(client, [
            {"title": f"{token} Data Science scholarship", "category": "Scholarships", "summary": "Funded study for Python and data science students.", "eligibility": {"nationalities": ["Nigeria", "Ghana"], "education_level": "Undergraduate students"}, "location": "Uyo, Nigeria"},
            {"title": f"{token} Kenya-only scholarship", "category": "Scholarship", "eligibility": {"countries": ["Kenya"]}},
        ], {"name": "Verified Uni", "verified": True, "slug": f"uni-{token}"})
        listed = {item["id"]: item for item in client.get(f"/api/v1/line?search={token}", headers=headers).json()["items"]}
        detail = client.get(f"/api/v1/line/{open_id}", headers=headers).json()
        assert detail["fit_score"] == listed[open_id]["fit_score"] and detail["fit_score"] >= 90
        assert "nationality" in detail["matched_factors"] and detail["organisation"]["verified"] is True
        assert detail["organisation"]["slug"] == f"uni-{token}" and detail["source"]["tier"] == "Verified Source"
        assert listed[closed_id]["fit_score"] == 0 and "Kenya" in listed[closed_id]["fit_reason"]
        eligibility = client.get(f"/api/v1/line/{open_id}/eligibility", headers=headers).json()
        assert "nationalities" in eligibility["matched"] and "nationalities" not in eligibility["missing"]
        assert "countries" in client.get(f"/api/v1/line/{closed_id}/eligibility", headers=headers).json()["missing"]


def test_patch_me_only_changes_sent_fields_and_validates_taxonomy() -> None:
    with TestClient(app) as client:
        headers, _ = register(client)
        full = {"nationality": "Nigerian", "location": "Lagos", "career_stage": "early career", "education_level": "bachelors", "interests": ["Jobs", "Fintech"], "skills": ["SQL"]}
        profile = client.patch("/api/v1/me", headers=headers, json=full).json()["profile"]
        assert profile["interests"] == ["job", "fintech"] and profile["career_stage"] == "early-career" and profile["education_level"] == "bachelors"
        assert profile["completion_percent"] == 100
        updated = client.patch("/api/v1/me", headers=headers, json={"location": "Uyo"}).json()["profile"]
        assert updated["location"] == "Uyo" and updated["interests"] == ["job", "fintech"] and updated["skills"] == ["SQL"]
        assert updated["education_level"] == "bachelors"
        assert client.patch("/api/v1/me", headers=headers, json={"interests": ["Underwater basket weaving"]}).status_code == 422
        assert client.patch("/api/v1/me", headers=headers, json={"career_stage": "astronaut"}).status_code == 422
        onboarding = client.patch("/api/v1/me/onboarding", headers=headers, json={"constraints": {"needs_funding": True}}).json()
        assert onboarding["constraints"]["needs_funding"] is True and onboarding["education_level"] == "bachelors"
        assert onboarding["location"] == "Uyo" and onboarding["can_enter_line"] is True


def test_taxonomy_is_public() -> None:
    with TestClient(app) as client:
        body = client.get("/api/v1/taxonomy").json()
        assert len(body["categories"]) == 16 and {"slug", "label", "description"} <= set(body["categories"][0])
        assert sum(len(field["tags"]) for field in body["interest_fields"]) >= 55
        labels = {item["label"] for item in body["locations"]}
        assert {"Akwa Ibom", "Lagos", "FCT Abuja", "Anywhere / Remote", "Africa-wide", "Worldwide"} <= labels
        assert [item["slug"] for item in body["career_stages"]] == ["secondary", "undergraduate", "graduate", "postgraduate", "early-career", "mid-career", "founder"]


def test_move_history_and_trail(monkeypatch) -> None:
    with TestClient(app) as client:
        headers = _pro_runner(client, monkeypatch)
        (opportunity_id,) = seed(client, [{"title": f"Trail {uuid4().hex[:8]} grant", "category": "Grant"}])
        for status, notes in (("planned", None), ("started", "Draft essay"), ("started", "Essay done"), ("submitted", None)):
            response = client.post(f"/api/v1/opportunities/{opportunity_id}/move", headers=headers, json={"status": status, "notes": notes})
            assert response.status_code == 200, response.text
        trail = client.get("/api/v1/trail", headers=headers).json()
        assert len(trail) == 1 and trail[0]["status"] == "submitted" and trail[0]["opportunity"]["id"] == opportunity_id
        history = client.get(f"/api/v1/trail/{opportunity_id}/history", headers=headers).json()
        assert [step["status"] for step in history] == ["planned", "started", "submitted"]
        other, _ = register(client)
        assert client.get(f"/api/v1/trail/{opportunity_id}/history", headers=other).json() == []


def test_export_and_delete_account(monkeypatch) -> None:
    with TestClient(app) as client:
        headers = _pro_runner(client, monkeypatch, nationality="Ghanaian", interests=["Grant"])
        (opportunity_id,) = seed(client, [{"title": f"Export {uuid4().hex[:8]} grant", "category": "Grant"}])
        client.post(f"/api/v1/opportunities/{opportunity_id}/lock", headers=headers)
        client.post(f"/api/v1/opportunities/{opportunity_id}/move", headers=headers, json={"status": "planned"})
        export = client.get("/api/v1/me/export", headers=headers).json()
        assert export["profile"]["nationality"] == "Ghanaian" and len(export["locks"]) == 1 and len(export["trail"]) == 1
        assert client.request("DELETE", "/api/v1/me", headers=headers, json={"confirmation": "nope"}).status_code == 422
        assert client.request("DELETE", "/api/v1/me", headers=headers, json={"confirmation": "DELETE MY ACCOUNT"}).status_code == 204
        me = client.get("/api/v1/me", headers=headers)
        assert me.status_code == 401 or me.json()["email"].startswith("deleted-")
