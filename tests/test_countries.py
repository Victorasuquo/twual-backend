from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import services, taxonomy
from app.main import app


def test_taxonomy_lists_every_country_and_regions_by_code():
    with TestClient(app) as client:
        data = client.get("/api/v1/taxonomy").json()
        names = {row["name"] for row in data["countries"]}
        assert len(data["countries"]) >= 249 and {"Nigeria", "Ghana", "United States", "India", "Brazil", "Germany"} <= names
        assert data["nationalities"][0] == data["countries"][0]["name"]
        assert data["legacy_nationalities"]["Nigerian"] == "Nigeria"

        nigeria = client.get("/api/v1/taxonomy/countries/ng/regions")
        assert nigeria.status_code == 200 and nigeria.headers["cache-control"].startswith("public")
        body = nigeria.json()
        assert body["region_label"] == "State" and len(body["regions"]) == 37 and "Lagos" in body["regions"] and "FCT Abuja" in body["regions"]
        us = client.get("/api/v1/taxonomy/countries/US/regions").json()
        assert "California" in us["regions"] and us["region_label"] == "State"
        assert "Ashanti" in client.get("/api/v1/taxonomy/countries/GH/regions").json()["regions"]
        assert client.get("/api/v1/taxonomy/countries/XX/regions").status_code == 404


def test_nationality_matches_country_names_and_old_adjectives():
    for value in ("Nigeria", "Nigerian"):
        profile = SimpleNamespace(nationality=value)
        assert services.nationality_matches(["Nigeria", "Ghana"], profile) is True
        assert services.nationality_matches("Africa", profile) is True
        assert services.nationality_matches(["Kenya"], profile) is False
    assert services.nationality_matches("Africa", SimpleNamespace(nationality="Germany")) is False
    assert services.nationality_matches(["Ivory Coast"], SimpleNamespace(nationality="Côte d'Ivoire")) is True
    assert services.nationality_matches("worldwide", SimpleNamespace(nationality="Brazil")) is True
    assert "south africa" in taxonomy.AFRICAN_COUNTRIES and "france" not in taxonomy.AFRICAN_COUNTRIES


def test_onboarding_accepts_any_country_and_region():
    email = "global-runner@example.com"
    with TestClient(app) as client:
        client.post("/api/v1/auth/register", json={"email": email, "password": "a-long-Passw0rd!", "full_name": "Ana Global", "accept_terms": True})
        token = client.post("/api/v1/auth/login", json={"email": email, "password": "a-long-Passw0rd!"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        saved = client.patch("/api/v1/me/onboarding", headers=headers, json={"profile": {"nationality": "Brazil", "location": "São Paulo, Brazil"}})
        assert saved.status_code == 200, saved.text
        assert saved.json()["nationality"] == "Brazil" and saved.json()["location"] == "São Paulo, Brazil"
