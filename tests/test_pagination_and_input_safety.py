"""Every opportunity list returns at most 20 per request, and hostile text is refused or neutralised."""

from uuid import uuid4

from fastapi.testclient import TestClient
from helpers_runner import install_quota, make_pro, register, run_db, seed
from sqlalchemy import update

from app.main import app
from app.models import User
from app.routers.auth import _google_name
from app.text_safety import like_pattern, person_name, strict_email

API = "/api/v1"


def _letters() -> str:
    return "".join(chr(97 + int(c, 16)) for c in uuid4().hex[:8])


def _admin(client) -> dict:
    headers, user_id = register(client, "Ada Admin")
    run_db(client, lambda db: db.execute(update(User).where(User.id == user_id).values(role="admin")))
    return headers


def _walk(client, url: str, headers: dict | None = None, params: dict | None = None, key: str = "items") -> list[dict]:
    seen, offset = [], 0
    while offset is not None:
        body = client.get(url, params={**(params or {}), "offset": offset}, headers=headers or {}).json()
        assert len(body[key]) <= 20
        seen += body[key]
        offset = body["next_offset"]
    return seen


def test_line_pages_are_twenty_at_most_and_walk_without_repeats(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        tag = _letters()
        seed(client, [{"title": f"{tag} fellowship {i}"} for i in range(45)])
        headers, user_id = register(client, "Pro Runner")
        make_pro(client, user_id)
        assert client.get(f"{API}/line", params={"limit": 21}, headers=headers).status_code == 422
        first = client.get(f"{API}/line", params={"search": tag}, headers=headers).json()
        assert len(first["items"]) == 20 and first["next_offset"] == 20
        ids = []
        offset = 0
        while offset is not None:
            page = client.get(f"{API}/line", params={"search": tag, "offset": offset}, headers=headers).json()
            ids += [item["id"] for item in page["items"]]
            offset = page["next_offset"]
        assert len(ids) == 45 and len(set(ids)) == 45


def test_admin_and_source_lists_are_paged(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        admin = _admin(client)
        tag = _letters()
        seed(client, [{"title": f"{tag} pending {i}", "status": "pending_review"} for i in range(23)])
        seed(client, [{"title": f"{tag} published {i}"} for i in range(25)])
        assert client.get(f"{API}/admin/opportunities", params={"limit": 50}, headers=admin).status_code == 422
        published = _walk(client, f"{API}/admin/opportunities", admin, {"q": tag})
        assert len(published) == 25 and all(item["status"] == "published" for item in published)
        reviews = client.get(f"{API}/admin/reviews", headers=admin).json()
        assert len(reviews["items"]) == 20 and reviews["total"] >= 23 and reviews["next_offset"] == 20
        assert set(client.get(f"{API}/admin/ingestion/candidates", headers=admin).json()) == {"items", "next_offset", "total"}
        assert client.get(f"{API}/admin/opportunities", headers=headers_of_runner(client)).status_code == 403


def headers_of_runner(client) -> dict:
    return register(client, "Plain Runner")[0]


def test_public_org_profile_sends_twenty_then_pages(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        slug = f"org-{_letters()}"
        seed(client, [{"title": f"Org item {i}"} for i in range(27)], organisation={"slug": slug})
        profile = client.get(f"{API}/public/orgs/{slug}").json()
        assert len(profile["opportunities"]) == 20 and profile["opportunities_next_offset"] == 20 and profile["opportunities_total"] == 27
        rest = client.get(f"{API}/public/orgs/{slug}/opportunities", params={"offset": 20}).json()
        assert len(rest["items"]) == 7 and rest["next_offset"] is None
        assert all(card["locked"] and "application_url" not in card for card in rest["items"])
        assert client.get(f"{API}/public/orgs/{slug}/opportunities", params={"limit": 100}).status_code == 422


def test_hostile_names_and_emails_are_refused() -> None:
    with TestClient(app) as client:
        def attempt(email: str, name: str) -> int:
            return client.post(f"{API}/auth/register", json={"email": email, "full_name": name, "password": "password123", "accept_terms": True}).status_code

        ok = f"runner-{uuid4().hex[:6]}@example.com"
        for name in ["Ada 😀", "Robert'); DROP TABLE users;--", "<script>alert(1)</script>", "Ad\u202eam", "A\u200bda", "Ada\r\nBcc: x@y.com", "1234"]:
            assert attempt(ok, name) == 422, name
        for email in ["a😀@example.com", "ünï@exämple.com", "a@x.com\nBcc:y@z.com", "x' OR '1'='1@example.com", "admin@localhost"]:
            assert attempt(email, "Ada Lovelace") == 422, email
        assert attempt(f"Mixed.Case+{uuid4().hex[:6]}@Example.COM", "Ọlá Àdébáyọ̀") == 201
        # Login with an injection string is just a failed login, never an error or a match.
        assert client.post(f"{API}/auth/login", json={"email": "x@example.com' OR 1=1 --", "password": "x"}).status_code == 422
        assert client.post(f"{API}/auth/login", json={"email": "nobody@example.com", "password": "' OR '1'='1"}).status_code == 401


def test_search_wildcards_and_sql_text_match_literally(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        tag = _letters()
        seed(client, [{"title": f"{tag} grant"}, {"title": f"{tag} 100% funded grant"}])
        headers, user_id = register(client, "Search Runner")
        make_pro(client, user_id)
        def titles(search: str) -> list[str]:
            response = client.get(f"{API}/line", params={"search": search}, headers=headers)
            assert response.status_code == 200
            return [item["title"] for item in response.json()["items"]]

        assert titles(f"{tag} 100%") == [f"{tag} 100% funded grant"]  # % is a character, not "anything"
        assert titles("%") == [] or all("%" in title for title in titles("%"))
        assert titles("_") == [] or all("_" in title for title in titles("_"))
        assert titles("' OR 1=1 --") == []
        assert titles("'; DROP TABLE opportunities; --") == []
        assert len(titles(tag)) == 2  # the table is still there
        admin = _admin(client)
        everyone = client.get(f"{API}/admin/customers", params={"q": "%"}, headers=admin).json()
        assert everyone["total"] == 0  # no customer has a % in their name or email


def test_text_safety_helpers() -> None:
    assert strict_email("  Ada@Example.COM ") == "ada@example.com"
    assert person_name("  Seán   O'Brien ") == "Seán O'Brien"
    assert like_pattern("50%_off\\") == "%50\\%\\_off\\\\%"
    assert _google_name("Ada 🚀 Lovelace", "ada.lovelace@gmail.com") == "ada lovelace"
    assert _google_name(None, "x9@gmail.com") == "Twual Runner"


def test_source_portal_list_is_paged_filtered_and_counted(monkeypatch) -> None:
    install_quota(monkeypatch)
    with TestClient(app) as client:
        headers, user_id = register(client, "Source Owner")
        run_db(client, lambda db: db.execute(update(User).where(User.id == user_id).values(email_verified=True)))
        org_id = client.post(f"{API}/sources/onboarding", headers=headers, json={"name": "Lagos Fund", "organisation_type": "foundation"}).json()["id"]
        seed(client, [{"title": f"Draft {i}", "status": "draft", "organisation_id": org_id} for i in range(22)])
        seed(client, [{"title": f"Live {i}", "organisation_id": org_id} for i in range(3)])
        first = client.get(f"{API}/sources/{org_id}/opportunities", headers=headers).json()
        assert len(first["items"]) == 20 and first["next_offset"] == 20 and first["total"] == 25
        assert first["status_counts"] == {"draft": 22, "published": 3}
        live = client.get(f"{API}/sources/{org_id}/opportunities", params={"status": "published"}, headers=headers).json()
        assert len(live["items"]) == 3 and all(item["status"] == "published" for item in live["items"])
        assert client.get(f"{API}/sources/{org_id}/opportunities", params={"status": "' OR 1=1"}, headers=headers).status_code == 422
        analytics = client.get(f"{API}/sources/{org_id}/analytics", headers=headers).json()
        assert analytics["status_counts"] == {"draft": 22, "published": 3} and isinstance(analytics["top"], list)
