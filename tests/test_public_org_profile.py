from fastapi.testclient import TestClient

from app.main import app
from app.models import OpportunityStatus, Organisation
from tests.test_reels import API, h, make_opportunity, make_org, run, yt


def test_public_org_profile_lists_open_opportunities_and_reels() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=True)
        slug = client.get(f"{API}/sources/{org_id}", headers=h(token)).json()["slug"]
        published = make_opportunity(client, org_id)
        draft = make_opportunity(client, org_id, status=OpportunityStatus.DRAFT)
        reel = client.post(f"{API}/sources/{org_id}/reels", headers=h(token), json={"url": yt(), "title": "Meet the fund"}).json()

        body = client.get(f"{API}/public/orgs/{slug}").json()  # no auth
        assert body["slug"] == slug and body["verified"] is True
        ids = [item["id"] for item in body["opportunities"]]
        assert published.id in ids and draft.id not in ids
        # Logged-out profile cards are teasers: no application link, no share code.
        assert all(item["locked"] and "share_code" not in item and "application_url" not in item for item in body["opportunities"])
        assert [item["id"] for item in body["reels"]] == [reel["id"]]


def test_pending_or_suspended_orgs_have_no_public_profile() -> None:
    with TestClient(app) as client:
        token, _, org_id = make_org(client, verified=False)
        slug = client.get(f"{API}/sources/{org_id}", headers=h(token)).json()["slug"]

        async def set_status(db, status):
            (await db.get(Organisation, org_id)).status = status

        for status in ("pending", "suspended", "rejected"):
            run(client, lambda db, s=status: set_status(db, s))
            assert client.get(f"{API}/public/orgs/{slug}").status_code == 404
        assert client.get(f"{API}/public/orgs/NOT_A_SLUG!").status_code == 404
