import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app import google_oidc
from app.config import get_settings
from app.main import app
from app.models import OAuthState, User

CLIENT_ID = "test-client.apps.googleusercontent.com"
TEST_KEY = "google-test-signing-key-0123456789-abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def google(monkeypatch):
    settings = get_settings()
    for key, value in {"google_client_id": CLIENT_ID, "google_client_secret": "secret", "frontend_url": "https://twual.com", "public_api_url": "https://api.twual.com", "expose_dev_tokens": False}.items():
        monkeypatch.setattr(settings, key, value)
    # Exercise the real claim checks with a symmetric key (RS256 is covered separately).
    monkeypatch.setattr(google_oidc, "ALGORITHMS", ["HS256"])
    monkeypatch.setattr(google_oidc, "signing_key", lambda token: TEST_KEY)
    state = {"claims": {}}

    async def fake_exchange(code: str, oauth_state: str, *, transport=None) -> str:
        assert code == "google-code"
        return jwt.encode(state["claims"], TEST_KEY, algorithm="HS256")

    monkeypatch.setattr(google_oidc, "exchange_code", fake_exchange)
    return state


@pytest.fixture
def client():
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def claims_for(expected_nonce: str, **overrides) -> dict:
    now = int(time.time())
    values = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": f"sub-{uuid4()}", "email": f"g-{uuid4()}@gmail.com", "email_verified": True, "name": "Ada Runner", "picture": "https://lh3.googleusercontent.com/a/x", "nonce": expected_nonce, "iat": now, "exp": now + 600}
    values.update(overrides)
    return values


def run_db(statement_factory):
    async def run():
        engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                result = await connection.execute(statement_factory())
                return result.mappings().all() if result.returns_rows else None
        finally:
            await engine.dispose()

    return asyncio.run(run())


def start(client, redirect: str = "/app/locker") -> tuple[str, str]:
    response = client.get("/api/v1/auth/google/start", params={"redirect": redirect})
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return query["state"][0], query["nonce"][0]


def callback(client, state: str):
    return client.get("/api/v1/auth/google/callback", params={"code": "google-code", "state": state})


def fragment(response) -> dict[str, str]:
    location = response.headers["location"]
    assert location.startswith("https://twual.com/auth/callback#")
    return {key: unquote(value) for key, value in (part.split("=", 1) for part in location.split("#", 1)[1].split("&"))}


def sign_in(client, google, **overrides) -> tuple[dict, dict]:
    state, nonce = start(client)
    google["claims"] = claims_for(nonce, **overrides)
    response = callback(client, state)
    assert response.status_code == 302
    values = fragment(response)
    assert "code" in values, values
    tokens = client.post("/api/v1/auth/google/exchange", json={"code": values["code"]})
    assert tokens.status_code == 200, tokens.text
    return values, tokens.json()


def test_start_without_configuration_returns_the_person_to_a_readable_error(client, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "google_client_id", "")
    response = client.get("/api/v1/auth/google/start", follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"].endswith("/auth/callback#error=google_unavailable")
    assert client.get("/api/v1/auth/providers").json() == {"password": True, "google": False}
    monkeypatch.setattr(get_settings(), "google_client_id", "client-id")
    monkeypatch.setattr(get_settings(), "google_client_secret", "secret")
    assert client.get("/api/v1/auth/providers").json()["google"] is True


def test_start_redirects_to_google_with_state_nonce_and_pkce(client, google) -> None:
    response = client.get("/api/v1/auth/google/start", params={"redirect": "/app"})
    location = urlsplit(response.headers["location"])
    assert response.status_code == 302 and location.netloc == "accounts.google.com"
    query = parse_qs(location.query)
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == ["https://api.twual.com/api/v1/auth/google/callback"]
    assert query["scope"] == ["openid email profile"] and query["code_challenge_method"] == ["S256"]
    assert query["state"][0] and query["nonce"][0] and query["code_challenge"][0]
    assert "twual_oauth_state" in response.headers["set-cookie"] and "HttpOnly" in response.headers["set-cookie"]
    stored = run_db(lambda: select(OAuthState).where(OAuthState.nonce == query["nonce"][0]))
    assert stored[0]["redirect_to"] == "/app" and stored[0]["state_hash"] != query["state"][0]


@pytest.mark.parametrize("value", ["https://evil.com", "//evil.com/x", "/\\evil.com", "javascript:alert(1)", "app", "/ok\nSet-Cookie: x"])
def test_redirect_target_must_be_relative(value) -> None:
    from app.routers.auth import safe_redirect_path

    assert safe_redirect_path(value) == "/app"
    assert safe_redirect_path("/app/locker?tab=1") == "/app/locker?tab=1"


def test_new_google_user_is_created_and_code_is_single_use(client, google) -> None:
    state, nonce = start(client, "/app/locker")
    google["claims"] = claims_for(nonce)
    values = fragment(callback(client, state))
    assert values["redirect"] == "/app/locker"
    first = client.post("/api/v1/auth/google/exchange", json={"code": values["code"]})
    assert first.status_code == 200
    assert client.post("/api/v1/auth/google/exchange", json={"code": values["code"]}).status_code == 400
    me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {first.json()['access_token']}"}).json()
    assert me["email"] == google["claims"]["email"] and me["google_linked"] is True and me["has_password"] is False
    user = run_db(lambda: select(User.__table__).where(User.email == google["claims"]["email"]))[0]
    assert user["email_verified"] and user["terms_accepted_at"] is not None and user["google_sub"] == google["claims"]["sub"]
    # Signing in again finds the same account by google_sub.
    _, again = sign_in(client, google, sub=google["claims"]["sub"], email=google["claims"]["email"])
    assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {again['access_token']}"}).json()["id"] == me["id"]


def test_state_is_single_use_and_bound_to_the_browser(client, google) -> None:
    state, nonce = start(client)
    google["claims"] = claims_for(nonce)
    assert "code" in fragment(callback(client, state))
    assert fragment(callback(client, state)) == {"error": "invalid_state"}
    state, nonce = start(client)
    client.cookies.clear()
    assert fragment(callback(client, state)) == {"error": "invalid_state"}
    assert fragment(client.get("/api/v1/auth/google/callback", params={"code": "x", "state": "forged"})) == {"error": "invalid_state"}
    assert fragment(client.get("/api/v1/auth/google/callback", params={"error": "access_denied"})) == {"error": "access_denied"}


def test_expired_state_is_rejected(client, google) -> None:
    state, nonce = start(client)
    google["claims"] = claims_for(nonce)
    run_db(lambda: update(OAuthState).where(OAuthState.nonce == nonce).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert fragment(callback(client, state)) == {"error": "invalid_state"}


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"nonce": "other-nonce"}, "invalid_token"),
        ({"aud": "someone-else"}, "invalid_token"),
        ({"iss": "https://evil.example"}, "invalid_token"),
        ({"exp": int(time.time()) - 3600}, "invalid_token"),
        ({"email_verified": False}, "email_not_verified"),
    ],
)
def test_id_token_claims_are_verified(client, google, overrides, error) -> None:
    state, nonce = start(client)
    google["claims"] = claims_for(nonce, **overrides)
    assert fragment(callback(client, state)) == {"error": error}


def test_accounts_iss_without_scheme_is_accepted(client, google) -> None:
    sign_in(client, google, iss="accounts.google.com")


def test_links_existing_account_by_email_and_drops_unverified_password(client, google) -> None:
    address = f"link-{uuid4()}@gmail.com"
    registered = client.post("/api/v1/auth/register", json={"email": address, "full_name": "Pre Registered", "password": "password123", "accept_terms": True}).json()
    _, tokens = sign_in(client, google, email=address)
    me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}).json()
    assert me["email"] == address and me["google_linked"] and me["has_password"] is False
    # Sessions created with the unverified password are revoked.
    assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {registered['access_token']}"}).status_code == 401


def test_conflicting_google_sub_is_rejected(client, google) -> None:
    address = f"conflict-{uuid4()}@gmail.com"
    sign_in(client, google, email=address, sub="sub-original")
    state, nonce = start(client)
    google["claims"] = claims_for(nonce, email=address, sub="sub-different")
    assert fragment(callback(client, state)) == {"error": "account_conflict"}


def test_exchange_code_expires_after_two_minutes(client, google) -> None:
    state, nonce = start(client)
    google["claims"] = claims_for(nonce)
    values = fragment(callback(client, state))
    run_db(lambda: update(OAuthState).where(OAuthState.nonce == nonce).values(used_at=datetime.now(timezone.utc) - timedelta(minutes=3)))
    assert client.post("/api/v1/auth/google/exchange", json={"code": values["code"]}).status_code == 400


def test_google_sign_in_promotes_allowlisted_admin(client, google, monkeypatch) -> None:
    address = f"admin-{uuid4()}@twual.com"
    monkeypatch.setattr(get_settings(), "admin_emails", address)
    _, tokens = sign_in(client, google, email=address)
    assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}).json()["role"] == "admin"


def test_code_exchange_posts_redirect_uri_and_pkce_verifier(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "google_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "google_client_secret", "secret")
    monkeypatch.setattr(settings, "public_api_url", "https://api.twual.com")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update({key: values[0] for key, values in parse_qs(request.content.decode()).items()})
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"id_token": "header.payload.sig"})

    assert asyncio.run(google_oidc.exchange_code("abc", "the-state", transport=httpx.MockTransport(handler))) == "header.payload.sig"
    assert seen["url"] == google_oidc.TOKEN_URL and seen["grant_type"] == "authorization_code"
    assert seen["redirect_uri"] == "https://api.twual.com/api/v1/auth/google/callback"
    assert seen["code_verifier"] == google_oidc.pkce_verifier("the-state") and 43 <= len(seen["code_verifier"]) <= 128
    failing = httpx.MockTransport(lambda request: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(google_oidc.GoogleAuthError, match="token_exchange_failed"):
        asyncio.run(google_oidc.exchange_code("abc", "the-state", transport=failing))


def test_rs256_verification_against_jwks_key(monkeypatch) -> None:
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(get_settings(), "google_client_id", CLIENT_ID)
    monkeypatch.setattr(google_oidc, "signing_key", lambda token: private_key.public_key())
    token = jwt.encode(claims_for("n-1"), private_key, algorithm="RS256", headers={"kid": "k1"})
    assert google_oidc.verify_id_token(token, "n-1")["aud"] == CLIENT_ID
    forged = jwt.encode(claims_for("n-1"), "not-the-key-" * 4, algorithm="HS256")
    with pytest.raises(google_oidc.GoogleAuthError):
        google_oidc.verify_id_token(forged, "n-1")


def test_google_sign_up_sends_one_welcome_email(client, google, monkeypatch) -> None:
    from app import notify as notify_module

    sent: list[dict] = []

    async def fake_resend(recipient, subject, html, **kwargs):
        sent.append({"to": recipient, "subject": subject})
        return f"msg-{len(sent)}", "sent"

    monkeypatch.setattr(notify_module, "send_resend_email", fake_resend)
    address, sub = f"welcome-{uuid4()}@gmail.com", f"sub-{uuid4()}"
    sign_in(client, google, email=address, sub=sub)
    sign_in(client, google, email=address, sub=sub)  # signing in again must not send a second welcome
    welcomes = [item for item in sent if item["to"] == address]
    assert len(welcomes) == 1, sent
