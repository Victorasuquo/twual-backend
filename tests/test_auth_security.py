import asyncio
import importlib
import os
import secrets
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import app.routers.auth as auth_router
from app import ingestion, middleware, security
from app.config import Settings, configured_cors_origins, get_settings, validate_production_config
from app.main import app
from app.models import User

PASSWORD = "password123"


# ------------------------------------------------------------------ helpers


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def ttl(self, key: str) -> int:
        return 42

    async def get(self, key: str):
        value = self.values.get(key)
        return None if value is None else str(value)


class DownRedis:
    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            raise ConnectionError("redis down")

        return fail


@pytest.fixture
def settings(monkeypatch):
    current = get_settings()
    return SimpleNamespace(set=lambda **values: [monkeypatch.setattr(current, key, value) for key, value in values.items()], current=current)


@pytest.fixture
def sent(monkeypatch):
    messages: list[dict] = []

    async def fake_send(db, to, template, context, *, user=None, category="transactional"):
        messages.append({"to": to, "template": template, "context": context})

    monkeypatch.setattr(auth_router, "send_template", fake_send)
    return messages


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def email() -> str:
    return f"sec-{uuid4()}@example.com"


def register(client: TestClient, address: str, password: str = PASSWORD) -> dict:
    response = client.post("/api/v1/auth/register", json={"email": address, "full_name": "Security Runner", "password": password, "accept_terms": True})
    assert response.status_code == 201, response.text
    return response.json()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def db_user(address: str) -> User:
    async def load() -> User:
        engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
        try:
            async with engine.connect() as connection:
                row = (await connection.execute(select(User.__table__).where(User.email == address))).mappings().one()
                return User(**dict(row))
        finally:
            await engine.dispose()

    return asyncio.run(load())


# ------------------------------------------------------------------ registration and tokens


def test_register_requires_accepting_terms(client) -> None:
    base = {"email": email(), "full_name": "Runner", "password": PASSWORD}
    assert client.post("/api/v1/auth/register", json=base).status_code == 422
    assert client.post("/api/v1/auth/register", json={**base, "accept_terms": False}).status_code == 422
    address = email()
    register(client, address)
    user = db_user(address)
    assert user.terms_accepted_at is not None and user.privacy_accepted_at is not None
    assert client.post("/api/v1/auth/register", json={**base, "email": address, "accept_terms": True}).status_code == 409


def test_dev_tokens_require_flag_and_sqlite(client, settings, sent) -> None:
    assert register(client, email())["verification_token"] is None
    settings.set(expose_dev_tokens=True)
    assert register(client, email())["verification_token"]
    settings.set(database_url="postgresql+asyncpg://user:pass@db.example.com/twual")
    assert not security.dev_tokens_exposed()


def test_register_sends_verification_email_and_verify_works(client, settings, sent) -> None:
    settings.set(expose_dev_tokens=True, frontend_url="https://twual.com")
    address = email()
    body = register(client, address)
    assert sent[-1]["template"] == "verify_email" and sent[-1]["to"] == address
    assert sent[-1]["context"]["link"] == f"https://twual.com/auth/verify?token={body['verification_token']}"
    assert sent[-1]["context"]["name"] == "Security Runner"
    assert client.post("/api/v1/auth/verify-email", json={"token": body["verification_token"]}).status_code == 200
    assert client.post("/api/v1/auth/verify-email", json={"token": body["verification_token"]}).status_code == 400
    me = client.get("/api/v1/me", headers=bearer(body["access_token"])).json()
    assert me["email_verified"] is True and me["has_password"] is True and me["google_linked"] is False
    resend = client.post("/api/v1/auth/resend-verification", headers=bearer(body["access_token"]))
    assert resend.json()["status"] == "already_verified"


def test_resend_verification_sends_a_new_link(client, settings, sent) -> None:
    settings.set(expose_dev_tokens=True)
    body = register(client, email())
    resend = client.post("/api/v1/auth/resend-verification", headers=bearer(body["access_token"]))
    assert resend.status_code == 200 and resend.json()["verification_token"]
    assert [item["template"] for item in sent] == ["verify_email", "verify_email"]
    assert client.post("/api/v1/auth/resend-verification").status_code == 401


def test_token_types_are_not_interchangeable(client) -> None:
    body = register(client, email())
    assert client.get("/api/v1/me", headers=bearer(body["refresh_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": body["access_token"]}).status_code == 401
    claims = jwt.decode(body["access_token"], options={"verify_signature": False})
    assert claims["type"] == "access" and claims["ver"] == 0 and claims["jti"]
    unversioned = jwt.encode({k: v for k, v in claims.items() if k != "ver"}, get_settings().jwt_secret, algorithm="HS256")
    assert client.get("/api/v1/me", headers=bearer(unversioned)).status_code == 401


def test_refresh_rotates_and_reuse_revokes_all_sessions(client) -> None:
    body = register(client, email())
    rotated = client.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert rotated.status_code == 200
    pair = rotated.json()
    assert pair["refresh_token"] != body["refresh_token"]
    assert client.get("/api/v1/me", headers=bearer(pair["access_token"])).status_code == 200
    # Replaying the spent refresh token is treated as theft: every session ends.
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]}).status_code == 401
    assert client.get("/api/v1/me", headers=bearer(pair["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]}).status_code == 401


def test_logout_ends_every_session(client) -> None:
    address = email()
    first = register(client, address)
    second = client.post("/api/v1/auth/login", json={"email": address, "password": PASSWORD}).json()
    assert client.post("/api/v1/auth/logout", headers=bearer(first["access_token"])).status_code == 204
    for token in (first["access_token"], second["access_token"]):
        assert client.get("/api/v1/me", headers=bearer(token)).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": second["refresh_token"]}).status_code == 401


def test_change_password(client) -> None:
    address = email()
    body = register(client, address)
    wrong = client.post("/api/v1/auth/change-password", headers=bearer(body["access_token"]), json={"current_password": "nope-nope", "new_password": "new-password-1"})
    assert wrong.status_code == 400
    changed = client.post("/api/v1/auth/change-password", headers=bearer(body["access_token"]), json={"current_password": PASSWORD, "new_password": "new-password-1"})
    assert changed.status_code == 200
    assert client.get("/api/v1/me", headers=bearer(body["access_token"])).status_code == 401
    assert client.get("/api/v1/me", headers=bearer(changed.json()["access_token"])).status_code == 200
    assert client.post("/api/v1/auth/login", json={"email": address, "password": PASSWORD}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": address, "password": "new-password-1"}).status_code == 200


def test_password_reset_is_generic_and_revokes_sessions(client, settings, sent) -> None:
    unknown = client.post("/api/v1/auth/request-password-reset", json={"email": email()})
    assert unknown.status_code == 200 and unknown.json() == {"status": "accepted", "reset_token": None, "verification_token": None}
    assert sent == []
    address = email()
    body = register(client, address)
    known = client.post("/api/v1/auth/request-password-reset", json={"email": address})
    assert known.json() == unknown.json()  # identical without the dev flag
    assert sent[-1]["template"] == "password_reset" and "/auth/reset?token=" in sent[-1]["context"]["link"]
    settings.set(expose_dev_tokens=True)
    token = client.post("/api/v1/auth/request-password-reset", json={"email": address}).json()["reset_token"]
    assert sent[-1]["context"]["link"].endswith(token)
    assert client.post("/api/v1/auth/confirm-password-reset", json={"token": token, "password": "short"}).status_code == 422
    assert client.post("/api/v1/auth/confirm-password-reset", json={"token": token, "password": "reset-password-1"}).status_code == 200
    assert client.post("/api/v1/auth/confirm-password-reset", json={"token": token, "password": "reset-password-2"}).status_code == 400
    assert client.get("/api/v1/me", headers=bearer(body["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": address, "password": "reset-password-1"}).status_code == 200


def test_deleted_accounts_cannot_sign_in(client) -> None:
    address = email()
    body = register(client, address)
    deleted = client.request("DELETE", "/api/v1/me", headers=bearer(body["access_token"]), json={"confirmation": "DELETE MY ACCOUNT"})
    assert deleted.status_code == 204
    assert client.get("/api/v1/me", headers=bearer(body["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": address, "password": PASSWORD}).status_code == 401


def test_login_hashes_even_for_unknown_users(client, monkeypatch) -> None:
    calls: list[str] = []
    original = security.verify_password

    def spy(value: str, hashed: str) -> bool:
        calls.append(hashed)
        return original(value, hashed)

    monkeypatch.setattr(security, "verify_password", spy)
    response = client.post("/api/v1/auth/login", json={"email": email(), "password": PASSWORD})
    assert response.status_code == 401 and response.json()["detail"] == "Invalid email or password"
    assert len(calls) == 1 and calls[0].startswith("$argon2")


def test_admin_allowlist_promotes_only_verified_emails(client, settings, sent) -> None:
    address = email()
    settings.set(admin_emails=f"other@example.com, {address.upper()}", expose_dev_tokens=True)
    body = register(client, address)
    login = client.post("/api/v1/auth/login", json={"email": address, "password": PASSWORD}).json()
    assert client.get("/api/v1/me", headers=bearer(login["access_token"])).json()["role"] == "runner"
    client.post("/api/v1/auth/verify-email", json={"token": body["verification_token"]})
    assert client.get("/api/v1/me", headers=bearer(login["access_token"])).json()["role"] == "admin"


# ------------------------------------------------------------------ configuration


def production(**overrides) -> Settings:
    values = {
        "app_env": "production",
        "database_url": "postgresql://user:pass@db.example.com:5432/twual",
        "mongodb_url": "mongodb+srv://user:pass@cluster.example.com/twual",
        "redis_url": "rediss://redis.example.com:6380/0",
        "jwt_secret": "Zq8-vR3_pL7xK2mN9bT4wY6cH1dF5gJ0sA8eU3iO7nM2kQ4rV9zX1yW6tB5pC3hL",
        "frontend_url": "https://twual.com",
        "public_api_url": "https://api.twual.com",
        "storage_access_key": "access",
        "storage_secret_key": "secret",
        "resend_api_key": "re_test",
        "paystack_secret_key": "sk_live_test_fixture",
        "paystack_pro_plan_code": "PLN_pro",
        "paystack_pro_yearly_plan_code": "PLN_pro_year",
        "metrics_token": "metrics-token",
        "clamav_host": "clamav.internal",
    }
    values.update(overrides)
    return Settings(**values)


def test_production_config_accepts_complete_settings() -> None:
    validate_production_config(production())
    validate_production_config(production(paystack_pro_usd_plan_code="PLN_usd", paystack_pro_usd_yearly_plan_code="PLN_usd_year"))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"jwt_secret": "replace-with-a-long-random-secret"}, "JWT_SECRET"),
        ({"jwt_secret": "dev-only-secret-change-this-before-deployment-1234567890"}, "JWT_SECRET"),
        ({"jwt_secret": "x" * 80}, "JWT_SECRET"),
        ({"jwt_secret": "Zq8-vR3_pL7xK2mN9bT4wY6cH1dF5gJ0"}, "JWT_SECRET"),
        ({"frontend_url": "http://twual.com"}, "FRONTEND_URL"),
        ({"public_api_url": "http://localhost:8000"}, "PUBLIC_API_URL"),
        ({"paystack_pro_plan_code": ""}, "PAYSTACK_PRO_PLAN_CODE"),
        ({"paystack_pro_yearly_plan_code": ""}, "PAYSTACK_PRO_YEARLY_PLAN_CODE"),
        ({"paystack_pro_usd_plan_code": "PLN_usd"}, "PAYSTACK_PRO_USD_YEARLY_PLAN_CODE"),
        ({"paystack_pro_usd_yearly_plan_code": "PLN_usd_year"}, "PAYSTACK_PRO_USD_PLAN_CODE"),
        ({"resend_from_email": "Twual <hello@twual.app>"}, "RESEND_FROM_EMAIL"),
        ({"resend_notifications_from_email": "x@eviltwual.com"}, "RESEND_NOTIFICATIONS_FROM_EMAIL"),
        ({"metrics_token": ""}, "METRICS_TOKEN"),
        ({"google_client_id": "id.apps.googleusercontent.com"}, "GOOGLE_CLIENT_SECRET"),
        ({"redis_url": "redis://localhost:6379/0"}, "REDIS_URL"),
    ],
)
def test_production_config_rejects_unsafe_values(overrides, message) -> None:
    with pytest.raises(RuntimeError, match=message):
        validate_production_config(production(**overrides))


def test_metrics_token_not_required_when_metrics_disabled() -> None:
    validate_production_config(production(metrics_token="", metrics_enabled=False))
    validate_production_config(production(resend_from_email="hi@mail.partner.org", resend_notifications_from_email="n@partner.org", resend_allowed_domains="twual.com,partner.org"))


def test_app_env_must_be_explicit_for_real_databases(monkeypatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    implicit = Settings(_env_file=None, database_url="postgresql://user:pass@db.example.com/twual")
    with pytest.raises(RuntimeError, match="APP_ENV must be set explicitly"):
        validate_production_config(implicit)
    with pytest.raises(RuntimeError, match="JWT_SECRET"):  # weak secret is fatal on any real database
        validate_production_config(Settings(_env_file=None, app_env="staging", database_url="postgresql://user:pass@db.example.com/twual"))
    validate_production_config(Settings(_env_file=None, app_env="development", database_url="postgresql://user:pass@db.example.com/twual", jwt_secret=secrets.token_urlsafe(64)))
    validate_production_config(Settings(_env_file=None))  # SQLite with the default env is fine
    with pytest.raises(RuntimeError, match="EXPOSE_DEV_TOKENS"):
        validate_production_config(Settings(_env_file=None, app_env="staging", database_url="postgresql://u:p@h/db", expose_dev_tokens=True))


def test_app_env_is_normalised() -> None:
    assert Settings(app_env=" Production ").app_env == "production"
    assert Settings(app_env="PRODUCTION").is_production


def test_cors_allows_localhost_only_in_development() -> None:
    dev = configured_cors_origins(Settings(app_env="development", frontend_url="http://localhost:5173"))
    assert "http://127.0.0.1:5173" in dev and "http://localhost:5173" in dev
    prod = configured_cors_origins(production(cors_origins="https://www.twual.com, http://localhost:5173"))
    assert prod == ["https://twual.com", "https://www.twual.com"]
    staging = configured_cors_origins(Settings(app_env="staging", frontend_url="https://staging.twual.com"))
    assert staging == ["https://staging.twual.com"]


def test_metrics_requires_bearer_token(client, settings) -> None:
    settings.set(metrics_enabled=True, metrics_token="")
    assert client.get("/api/v1/metrics").status_code == 200  # development, no token configured
    settings.set(metrics_token="s3cret-metrics")
    assert client.get("/api/v1/metrics").status_code == 401
    assert client.get("/api/v1/metrics", headers=bearer("wrong")).status_code == 401
    ok = client.get("/api/v1/metrics", headers=bearer("s3cret-metrics"))
    assert ok.status_code == 200
    assert 'path="/api/v1/health/live"' in ok.text or "twual_http_requests_total" in ok.text
    settings.set(metrics_token="", app_env="production")
    assert client.get("/api/v1/metrics").status_code == 404


def test_metrics_use_route_templates(client, settings) -> None:
    settings.set(metrics_enabled=True, metrics_token="")
    code = uuid4().hex[:8]
    client.get(f"/api/v1/public/opportunities/{code}")
    body = client.get("/api/v1/metrics").text
    assert 'path="/public/opportunities/{share_code}"' in body
    assert f"/public/opportunities/{code}" not in body


def test_docs_disabled_in_production(monkeypatch) -> None:
    import app.main as main_module

    monkeypatch.setattr(get_settings(), "app_env", "production")
    try:
        reloaded = importlib.reload(main_module)
        paths = {getattr(route, "path", "") for route in reloaded.app.routes}
        assert not {"/docs", "/redoc", "/openapi.json"} & paths
    finally:
        monkeypatch.setattr(get_settings(), "app_env", "development")
        reloaded = importlib.reload(main_module)
    assert "/docs" in {getattr(route, "path", "") for route in reloaded.app.routes}


# ------------------------------------------------------------------ rate limiting


def fake_request(peer: str, forwarded: str | None = None):
    headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)


def test_client_ip_honours_only_trusted_proxies() -> None:
    untrusted = Settings(forwarded_allow_ips="")
    assert middleware.client_ip(fake_request("203.0.113.9", "1.2.3.4"), untrusted) == "203.0.113.9"
    alb = Settings(forwarded_allow_ips="10.0.0.0/16, 10.1.2.3")
    assert middleware.client_ip(fake_request("10.0.4.5", "6.6.6.6, 198.51.100.7"), alb) == "198.51.100.7"
    assert middleware.client_ip(fake_request("10.0.4.5", "6.6.6.6, 198.51.100.7, 10.1.2.3"), alb) == "198.51.100.7"
    assert middleware.client_ip(fake_request("203.0.113.9", "198.51.100.7"), alb) == "203.0.113.9"
    anyone = Settings(forwarded_allow_ips="*")
    assert middleware.client_ip(fake_request("172.16.0.1", "198.51.100.7, 172.16.0.9"), anyone) == "198.51.100.7"


def test_auth_routes_have_a_stricter_ip_bucket(client, settings, monkeypatch) -> None:
    fake = FakeRedis()
    monkeypatch.setattr(middleware, "redis_client", lambda: fake)
    settings.set(rate_limit_enabled=True, auth_rate_limit_per_minute=3, rate_limit_per_minute=100)
    codes = [client.post("/api/v1/auth/login", json={"email": email(), "password": "x"}).status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]
    limited = client.post("/api/v1/auth/login", json={"email": email(), "password": "x"})
    assert limited.status_code == 429 and limited.headers["Retry-After"] == "42"
    # Non-auth routes still have budget, and health checks are never counted.
    assert client.get("/api/v1/billing/plans").status_code == 200
    assert all(client.get("/api/v1/health/live").status_code == 200 for _ in range(5))
    assert not any("health" in key for key in fake.values)


def test_per_email_limits_on_login_and_reset(client, settings, monkeypatch) -> None:
    fake = FakeRedis()
    monkeypatch.setattr(middleware, "redis_client", lambda: fake)
    settings.set(rate_limit_enabled=True, auth_rate_limit_per_minute=1000, rate_limit_per_minute=1000)
    address = email()
    register(client, address)
    for _ in range(5):
        assert client.post("/api/v1/auth/login", json={"email": address, "password": "wrong-password"}).status_code == 401
    blocked = client.post("/api/v1/auth/login", json={"email": address, "password": PASSWORD})
    assert blocked.status_code == 429 and "Retry-After" in blocked.headers
    other = email()
    codes = [client.post("/api/v1/auth/request-password-reset", json={"email": other}).status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


def test_redis_outage_fails_closed_in_production_except_webhook_and_health(client, settings, monkeypatch) -> None:
    monkeypatch.setattr(middleware, "redis_client", lambda: DownRedis())
    settings.set(rate_limit_enabled=True)
    assert client.get("/api/v1/billing/plans").status_code == 200  # development fails open
    settings.set(app_env="production")
    assert client.get("/api/v1/billing/plans").status_code == 503
    assert client.get("/api/v1/health/live").status_code == 200
    webhook = client.post("/api/v1/billing/paystack/webhook", content=b"{}", headers={"x-paystack-signature": "bad"})
    assert webhook.status_code not in {429, 503}


# ------------------------------------------------------------------ SSRF-safe ingestion


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x", "http://10.1.2.3/", "http://192.168.0.1/", "http://172.16.5.4/",
        "http://169.254.169.254/latest/meta-data/", "http://100.64.0.1/", "http://0.0.0.0/",
        "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://[fe80::1]/", "http://224.0.0.1/",
        "http://240.0.0.1/", "http://localhost/", "http://example.com:8080/", "ftp://example.com/",
        "file:///etc/passwd", "javascript:alert(1)", "http://user:pass@example.com/",
    ],
)
def test_unsafe_source_urls_are_blocked(url) -> None:
    with pytest.raises(ingestion.SourceFetchError):
        asyncio.run(ingestion.fetch_source(url, transport=httpx.MockTransport(lambda request: httpx.Response(200))))


def resolver(mapping: dict[str, str]):
    async def resolve(host: str, port: int) -> list[str]:
        return [mapping[host]]

    return resolve


def test_dns_resolving_to_private_addresses_is_blocked(monkeypatch) -> None:
    monkeypatch.setattr(ingestion, "resolve_host", resolver({"rebind.example": "10.0.0.7"}))
    with pytest.raises(ingestion.SourceFetchError, match="Private"):
        asyncio.run(ingestion.fetch_source("https://rebind.example/page"))
    monkeypatch.setattr(ingestion, "resolve_host", resolver({"mapped.example": "::ffff:169.254.169.254"}))
    with pytest.raises(ingestion.SourceFetchError, match="Private"):
        asyncio.run(ingestion.fetch_source("https://mapped.example/page"))


def test_fetch_pins_the_checked_address_and_follows_safe_redirects(monkeypatch) -> None:
    monkeypatch.setattr(ingestion, "resolve_host", resolver({"public.example": "93.184.216.34", "next.example": "93.184.216.35"}))
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers["host"]))
        if request.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"location": "https://next.example/final"})
        return httpx.Response(200, content=b"<html><title>Ok</title></html>", headers={"content-type": "text/html"})

    body, content_type = asyncio.run(ingestion.fetch_source("https://public.example/start", transport=httpx.MockTransport(handler)))
    assert body.startswith(b"<html>") and content_type == "text/html"
    assert seen == [("https://93.184.216.34/start", "public.example"), ("https://93.184.216.35/final", "next.example")]


def test_redirect_to_private_address_is_blocked(monkeypatch) -> None:
    monkeypatch.setattr(ingestion, "resolve_host", resolver({"public.example": "93.184.216.34", "internal.example": "192.168.1.10"}))
    transport = httpx.MockTransport(lambda request: httpx.Response(301, headers={"location": "http://internal.example/admin"}))
    with pytest.raises(ingestion.SourceFetchError, match="Private"):
        asyncio.run(ingestion.fetch_source("https://public.example/", transport=transport))
    transport = httpx.MockTransport(lambda request: httpx.Response(302, headers={"location": "http://169.254.169.254/"}))
    with pytest.raises(ingestion.SourceFetchError, match="Private"):
        asyncio.run(ingestion.fetch_source("https://public.example/", transport=transport))


def test_redirect_limit_and_size_cap(monkeypatch) -> None:
    monkeypatch.setattr(ingestion, "resolve_host", resolver({"public.example": "93.184.216.34"}))
    loop = httpx.MockTransport(lambda request: httpx.Response(302, headers={"location": "/again"}))
    with pytest.raises(ingestion.SourceFetchError, match="too many"):
        asyncio.run(ingestion.fetch_source("https://public.example/", transport=loop))
    monkeypatch.setattr(ingestion, "MAX_SOURCE_BYTES", 1024)
    big = httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * 2048))
    with pytest.raises(ingestion.SourceFetchError, match="too large"):
        asyncio.run(ingestion.fetch_source("https://public.example/", transport=big))


def test_extracted_application_urls_are_http_only() -> None:
    html = b"<html><title>Grant</title><a href='javascript:alert(1)//apply'>Apply</a><a href='data:text/html,apply'>x</a></html>"
    item = ingestion.extract_opportunity("https://official.example/grant", html, "text/html")
    assert item.application_url == "https://official.example/grant"
    payload = b'{"title": "Grant", "summary": "Funding", "application_url": "javascript:alert(1)"}'
    item = ingestion.extract_opportunity("https://official.example/grant.json", payload, "application/json")
    assert item.application_url == "https://official.example/grant.json"


def test_admin_ingestion_errors_are_generic(client, settings, sent, monkeypatch) -> None:
    import app.routers.admin as admin_router

    address = email()
    settings.set(admin_emails=address, expose_dev_tokens=True)
    body = register(client, address)
    client.post("/api/v1/auth/verify-email", json={"token": body["verification_token"]})
    headers = bearer(client.post("/api/v1/auth/login", json={"email": address, "password": PASSWORD}).json()["access_token"])
    created = client.post("/api/v1/admin/ingestion/sources", headers=headers, json={"name": "Probe", "source_url": "https://official.example/feed", "source_type": "official_web"})
    assert created.status_code == 201, created.text

    async def leaky(url: str):
        raise ingestion.SourceFetchError("connect to 10.0.0.5:6379 refused (internal-redis.svc)")

    monkeypatch.setattr(admin_router, "fetch_source", leaky)
    response = client.post(f"/api/v1/admin/ingestion/sources/{created.json()['id']}/run", headers=headers)
    assert response.status_code == 502
    assert "10.0.0.5" not in response.text and "internal" not in response.text


def test_jwt_iat_is_recent(client) -> None:
    body = register(client, email())
    claims = jwt.decode(body["refresh_token"], options={"verify_signature": False})
    assert claims["type"] == "refresh" and abs(claims["iat"] - time.time()) < 60


def test_failed_logins_from_one_ip_do_not_lock_out_the_owner_elsewhere(client, settings, monkeypatch) -> None:
    fake = FakeRedis()
    monkeypatch.setattr(middleware, "redis_client", lambda: fake)
    settings.set(rate_limit_enabled=True, auth_rate_limit_per_minute=1000, rate_limit_per_minute=1000, forwarded_allow_ips="*")
    address = email()
    register(client, address)
    attacker = {"X-Forwarded-For": "203.0.113.66"}
    for _ in range(5):
        assert client.post("/api/v1/auth/login", headers=attacker, json={"email": address, "password": "wrong-password"}).status_code == 401
    assert client.post("/api/v1/auth/login", headers=attacker, json={"email": address, "password": PASSWORD}).status_code == 429
    owner = client.post("/api/v1/auth/login", headers={"X-Forwarded-For": "198.51.100.20"}, json={"email": address, "password": PASSWORD})
    assert owner.status_code == 200


def test_google_only_account_cannot_set_a_password_with_just_an_access_token(client) -> None:
    from app.db import SessionLocal
    from app.models import User

    address = email()
    tokens = register(client, address)
    access = tokens["access_token"] if isinstance(tokens, dict) else tokens

    async def drop_password():
        async with SessionLocal() as db:
            user = await db.scalar(select(User).where(User.email == address))
            user.password_hash = None
            await db.commit()
    client.portal.call(drop_password)
    response = client.post("/api/v1/auth/change-password", headers=bearer(access), json={"new_password": "brand-new-pass-1"})
    assert response.status_code == 409


def test_confirming_email_sends_one_welcome_email(client, settings, sent, monkeypatch) -> None:
    from app import notify as notify_module

    delivered: list[dict] = []

    async def fake_resend(recipient, subject, html, **kwargs):
        delivered.append({"to": recipient, "subject": subject})
        return f"msg-{len(delivered)}", "sent"

    monkeypatch.setattr(notify_module, "send_resend_email", fake_resend)
    settings.set(expose_dev_tokens=True, frontend_url="https://twual.com")
    address = email()
    body = register(client, address)
    assert not [item for item in delivered if item["to"] == address]  # no welcome before the address is proven
    assert client.post("/api/v1/auth/verify-email", json={"token": body["verification_token"]}).status_code == 200
    assert len([item for item in delivered if item["to"] == address]) == 1
