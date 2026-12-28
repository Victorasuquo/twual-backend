"""Password hashing and typed JWTs.

Every token carries `type` (access or refresh), `ver` (the user's token_version) and a
unique `jti`. Bumping `User.token_version` revokes every token issued before the bump.
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from functools import cache
from typing import TYPE_CHECKING, Any

import jwt
from pwdlib import PasswordHash

from .config import get_settings

if TYPE_CHECKING:
    from .models import User

password_hash = PasswordHash.recommended()

ACCESS = "access"
REFRESH = "refresh"


def hash_password(value: str) -> str:
    return password_hash.hash(value)


def verify_password(value: str, hashed: str) -> bool:
    try:
        return password_hash.verify(value, hashed)
    except Exception:  # noqa: BLE001 - a malformed stored hash is a failed login, not a 500.
        return False


@cache
def _dummy_hash() -> str:
    return hash_password(secrets.token_urlsafe(24))


def verify_password_or_dummy(value: str, hashed: str | None) -> bool:
    """Verify a password with the same cost whether or not the account (or its hash) exists."""
    if not hashed:
        verify_password(value, _dummy_hash())
        return False
    return verify_password(value, hashed)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def dev_tokens_exposed() -> bool:
    """Tokens may be echoed in API responses only with the explicit dev flag on SQLite."""
    settings = get_settings()
    return bool(settings.expose_dev_tokens and settings.uses_sqlite)


def _create_token(user: "User", token_type: str, expires: timedelta) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": user.id,
        "role": user.role,
        "type": token_type,
        "ver": int(user.token_version or 0),
        "jti": secrets.token_urlsafe(16),
        "iss": settings.jwt_issuer,
        "iat": now,
        "exp": now + expires,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def create_access_token(user: "User") -> str:
    return _create_token(user, ACCESS, timedelta(minutes=get_settings().access_token_minutes))


def create_refresh_token(user: "User") -> str:
    return _create_token(user, REFRESH, timedelta(days=get_settings().refresh_token_days))


def create_token_pair(user: "User") -> tuple[str, str]:
    return create_access_token(user), create_refresh_token(user)


def decode_token(token: str, expected_type: str) -> dict[str, Any]:
    """Decode and verify a Twual JWT of the given type. Raises jwt.PyJWTError or ValueError."""
    settings = get_settings()
    claims = jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=["HS256"],
        issuer=settings.jwt_issuer,
        options={"require": ["sub", "type", "ver", "jti", "exp", "iat", "iss"]},
    )
    if claims.get("type") != expected_type:
        raise ValueError("wrong token type")
    if not isinstance(claims.get("ver"), int):
        raise TypeError("invalid token version")
    return claims


def decode_access_token(token: str) -> dict[str, Any]:
    return decode_token(token, ACCESS)


def decode_refresh_token(token: str) -> dict[str, Any]:
    return decode_token(token, REFRESH)
