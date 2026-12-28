"""Server-side Google OpenID Connect helpers (authorization-code flow with PKCE)."""

from __future__ import annotations

import base64
import hashlib
import hmac
from functools import lru_cache
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from .config import Settings, get_settings

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
# Module-level so tests can exercise the claim checks with a symmetric key when the
# optional `cryptography` backend for RS256 is not installed.
ALGORITHMS = ["RS256"]


class GoogleAuthError(Exception):
    """Raised with a short, user-safe error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def redirect_uri(settings: Settings | None = None) -> str:
    current = settings or get_settings()
    return f"{current.public_api_url.rstrip('/')}{current.api_prefix}/auth/google/callback"


def pkce_verifier(state: str, settings: Settings | None = None) -> str:
    """Derive the PKCE verifier from the state with the server secret, so nothing extra is stored."""
    current = settings or get_settings()
    digest = hmac.new(current.jwt_secret.encode(), f"google-pkce:{state}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest + digest).decode().rstrip("=")  # 86 chars, within 43..128


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def authorization_url(state: str, nonce: str, settings: Settings | None = None) -> str:
    current = settings or get_settings()
    query = {
        "client_id": current.google_client_id,
        "redirect_uri": redirect_uri(current),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": pkce_challenge(pkce_verifier(state, current)),
        "code_challenge_method": "S256",
        "prompt": "select_account",
        "access_type": "online",
    }
    return f"{AUTHORIZE_URL}?{urlencode(query)}"


async def exchange_code(code: str, state: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Exchange the authorization code for tokens and return the raw id_token."""
    settings = get_settings()
    data = {
        "code": code,
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "redirect_uri": redirect_uri(settings),
        "grant_type": "authorization_code",
        "code_verifier": pkce_verifier(state, settings),
    }
    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as client:
            response = await client.post(TOKEN_URL, data=data, headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise GoogleAuthError("token_exchange_failed")
        id_token = response.json().get("id_token")
    except (httpx.HTTPError, ValueError) as exc:
        raise GoogleAuthError("token_exchange_failed") from exc
    if not isinstance(id_token, str) or not id_token:
        raise GoogleAuthError("token_exchange_failed")
    return id_token


@lru_cache(maxsize=1)
def _jwks_client() -> jwt.PyJWKClient:
    return jwt.PyJWKClient(JWKS_URL, cache_keys=True, lifespan=3600, timeout=10)


def signing_key(id_token: str) -> Any:
    return _jwks_client().get_signing_key_from_jwt(id_token).key


def verify_id_token(id_token: str, nonce: str) -> dict[str, Any]:
    """Verify signature (Google JWKS), aud, iss, exp, nonce and email_verified."""
    settings = get_settings()
    try:
        key = signing_key(id_token)
        claims = jwt.decode(
            id_token,
            key,
            algorithms=ALGORITHMS,
            audience=settings.google_client_id,
            options={"require": ["iss", "aud", "sub", "exp", "iat"]},
            leeway=30,
        )
    except Exception as exc:
        raise GoogleAuthError("invalid_token") from exc
    if claims.get("iss") not in ISSUERS:
        raise GoogleAuthError("invalid_token")
    if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
        raise GoogleAuthError("invalid_token")
    if claims.get("email_verified") not in (True, "true") or not claims.get("email"):
        raise GoogleAuthError("email_not_verified")
    return claims
