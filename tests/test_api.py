from uuid import uuid4

from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


def test_runner_account_and_profile_loop(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "expose_dev_tokens", True)
    email = f"runner-{uuid4()}@example.com"
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/auth/register",
            json={"email": email, "full_name": "Integration Runner", "password": "password123", "accept_terms": True},
        )
        assert response.status_code == 201
        body = response.json()
        assert body["access_token"]
        assert body["refresh_token"]

        verification = client.post("/api/v1/auth/verify-email", json={"token": body["verification_token"]})
        assert verification.status_code == 200

        refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]})
        assert refresh.status_code == 200

        profile = client.patch(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {body['access_token']}"},
            json={
                "nationality": "Nigerian",
                "location": "Uyo",
                "career_stage": "student",
                "interests": ["Fellowships"],
                "skills": ["research"],
            },
        )
        assert profile.status_code == 200
        assert profile.json()["profile"]["completion_percent"] == 100

        line = client.get("/api/v1/line?search=fellowship&limit=10", headers={"Authorization": f"Bearer {body['access_token']}"})
        assert line.status_code == 200
        assert isinstance(line.json()["items"], list) and "quota" in line.json()

        notifications = client.get("/api/v1/notifications", headers={"Authorization": f"Bearer {body['access_token']}"})
        assert notifications.status_code == 200
        assert isinstance(notifications.json(), list)
