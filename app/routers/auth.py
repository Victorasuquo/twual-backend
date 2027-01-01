import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import google_oidc
from ..config import get_settings
from ..db import get_db
from ..dependencies import SUSPENDED_DETAIL, current_user
from ..middleware import check_email_limit, client_ip, enforce_email_limit, record_email_failure

LOGIN_ANY_IP_LIMIT = 50
from ..models import ActionToken, OAuthState, RunnerProfile, User
from ..notify import send_template, send_welcome_once
from ..schemas import (
    AcceptedResponse,
    ActionTokenRequest,
    ChangePasswordRequest,
    GoogleExchangeRequest,
    LoginRequest,
    PasswordResetConfirm,
    PasswordResetRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
)
from ..security import (
    create_token_pair,
    decode_refresh_token,
    dev_tokens_exposed,
    hash_password,
    hash_token,
    verify_password,
    verify_password_or_dummy,
)
from ..text_safety import person_name, strict_email
from .common import is_expired

logger = logging.getLogger("twual.auth")
router = APIRouter()

VERIFY_TTL = timedelta(hours=24)
RESET_TTL = timedelta(hours=1)
OAUTH_STATE_TTL = timedelta(minutes=10)
OAUTH_EXCHANGE_TTL = timedelta(minutes=2)
OAUTH_COOKIE = "twual_oauth_state"
REFRESH_USED = "refresh_used"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _pair(user: User, **extra: str | None) -> TokenResponse:
    access, refresh = create_token_pair(user)
    return TokenResponse(access_token=access, refresh_token=refresh, **extra)


def _frontend(path: str) -> str:
    return f"{get_settings().frontend_url.rstrip('/')}{path}"


def promote_if_admin(user: User) -> None:
    """Promote allowlisted users, but only once their email ownership is verified."""
    if user.email_verified and user.role != "admin" and user.email.lower() in get_settings().admin_email_set:
        user.role = "admin"
        logger.info("promoted allowlisted admin %s", user.id)


def _issue_token(db: AsyncSession, user_id: str, kind: str, ttl: timedelta) -> str:
    raw = secrets.token_urlsafe(32)
    db.add(ActionToken(user_id=user_id, token_hash=hash_token(raw), kind=kind, expires_at=_now() + ttl))
    return raw


async def _send_verification(db: AsyncSession, user: User) -> str:
    raw = _issue_token(db, user.id, "email_verification", VERIFY_TTL)
    link = _frontend(f"/auth/verify?token={quote(raw)}")
    await send_template(db, user.email, "verify_email", {"name": user.full_name, "link": link}, user=user)
    return raw


async def _consume_action_token(db: AsyncSession, raw: str, kind: str) -> ActionToken | None:
    token = await db.scalar(select(ActionToken).where(ActionToken.token_hash == hash_token(raw), ActionToken.kind == kind))
    if not token or token.used_at or is_expired(token.expires_at):
        return None
    token.used_at = _now()
    return token


async def _active_user(db: AsyncSession, user_id: str | None) -> User | None:
    user = await db.get(User, user_id) if user_id else None
    return user if user and user.deleted_at is None and user.suspended_at is None else None


@router.post("/auth/register", response_model=TokenResponse, status_code=201)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    email = payload.email.lower()
    existing = await db.scalar(select(User).where(User.email == email))
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    now = _now()
    user = User(email=email, full_name=payload.full_name.strip(), password_hash=hash_password(payload.password), terms_accepted_at=now, privacy_accepted_at=now, token_version=0)
    db.add(user)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="An account with this email already exists") from None
    db.add(RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={}))
    raw = await _send_verification(db, user)
    await db.commit()
    return _pair(user, verification_token=raw if dev_tokens_exposed() else None)


@router.post("/auth/login", response_model=TokenResponse)
async def login(payload: LoginRequest, request: Request, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    email = payload.email.lower()
    # Keyed on email+IP so a stranger cannot lock a Runner out by failing on purpose; the
    # email-only budget is large and only stops guessing spread across many IPs.
    ip_key = f"{email}|{client_ip(request)}"
    await check_email_limit("login", ip_key)
    await check_email_limit("login_any_ip", email, limit=LOGIN_ANY_IP_LIMIT)
    user = await db.scalar(select(User).where(User.email == email))
    # Always run one password hash so response time does not reveal whether the account exists.
    valid = verify_password_or_dummy(payload.password, user.password_hash if user else None)
    if not user or not valid or user.deleted_at is not None:
        await record_email_failure("login", ip_key)
        await record_email_failure("login_any_ip", email)
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if user.suspended_at is not None:  # only revealed after a correct password
        raise HTTPException(status_code=403, detail=SUSPENDED_DETAIL)
    promote_if_admin(user)
    await db.commit()
    return _pair(user)


@router.post("/auth/refresh", response_model=TokenResponse)
async def refresh(payload: RefreshRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    """Rotate a refresh token. Each refresh token works once; replaying one revokes every session."""
    try:
        claims = decode_refresh_token(payload.refresh_token)
    except (ValueError, TypeError, jwt.PyJWTError) as exc:
        raise HTTPException(status_code=401, detail="Invalid refresh token") from exc
    user = await _active_user(db, str(claims["sub"]))
    if not user or int(user.token_version or 0) != claims["ver"]:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    user_id = user.id
    expires_at = datetime.fromtimestamp(int(claims["exp"]), tz=timezone.utc)
    db.add(ActionToken(user_id=user_id, token_hash=hash_token(f"refresh:{claims['jti']}"), kind=REFRESH_USED, expires_at=expires_at, used_at=_now()))
    try:
        await db.flush()
    except IntegrityError:
        # The jti was already spent: a stolen or replayed token. End every session for this user.
        await db.rollback()
        await db.execute(update(User).where(User.id == user_id, User.token_version == claims["ver"]).values(token_version=User.token_version + 1))
        await db.commit()
        logger.warning("refresh token reuse detected for user %s", user_id)
        raise HTTPException(status_code=401, detail="Invalid refresh token") from None
    await db.commit()
    return _pair(user)


@router.post("/auth/logout", status_code=204)
async def logout(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> Response:
    """End every session for this account (all devices)."""
    user.token_version = int(user.token_version or 0) + 1
    await db.commit()
    return Response(status_code=204)


@router.post("/auth/change-password", response_model=TokenResponse)
async def change_password(payload: ChangePasswordRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> TokenResponse:
    """Change the password. Other sessions are signed out.

    Google-only accounts have no current password to prove, so a stolen access token could
    otherwise add a permanent password; they set one through the emailed reset link instead.
    """
    if not user.password_hash:
        raise HTTPException(status_code=409, detail="Use the emailed link to set a password for a Google account")
    await check_email_limit("change_password", user.email)
    if not payload.current_password or not verify_password(payload.current_password, user.password_hash):
        await record_email_failure("change_password", user.email)
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    user.password_hash = hash_password(payload.new_password)
    user.token_version = int(user.token_version or 0) + 1
    await db.commit()
    return _pair(user)


@router.post("/auth/verify-email")
async def verify_email(payload: ActionTokenRequest, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    token = await _consume_action_token(db, payload.token, "email_verification")
    user = await _active_user(db, token.user_id if token else None)
    if not token or not user:
        raise HTTPException(status_code=400, detail="Invalid or expired verification token")
    user.email_verified = True
    promote_if_admin(user)
    await send_welcome_once(db, user)
    await db.commit()
    return {"status": "verified"}


@router.post("/auth/resend-verification", response_model=AcceptedResponse)
async def resend_verification(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> AcceptedResponse:
    if user.email_verified:
        return AcceptedResponse(status="already_verified")
    await enforce_email_limit("verify", user.email)
    raw = await _send_verification(db, user)
    await db.commit()
    return AcceptedResponse(verification_token=raw if dev_tokens_exposed() else None)


@router.post("/auth/request-password-reset", response_model=AcceptedResponse)
async def request_password_reset(payload: PasswordResetRequest, db: AsyncSession = Depends(get_db)) -> AcceptedResponse:
    """Always answers "accepted" so the response never reveals whether an account exists."""
    email = payload.email.lower()
    await enforce_email_limit("password_reset", email)
    user = await db.scalar(select(User).where(User.email == email))
    response = AcceptedResponse()
    if user and user.deleted_at is None:
        raw = _issue_token(db, user.id, "password_reset", RESET_TTL)
        link = _frontend(f"/auth/reset?token={quote(raw)}")
        await send_template(db, user.email, "password_reset", {"name": user.full_name, "link": link}, user=user)
        await db.commit()
        if dev_tokens_exposed():
            response.reset_token = raw
    return response


@router.post("/auth/confirm-password-reset")
async def confirm_password_reset(payload: PasswordResetConfirm, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    action = await _consume_action_token(db, payload.token, "password_reset")
    user = await _active_user(db, action.user_id if action else None)
    if not action or not user:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token")
    user.password_hash = hash_password(payload.password)
    user.token_version = int(user.token_version or 0) + 1
    user.email_verified = True  # following the emailed link proves ownership of the inbox
    now = _now()
    await db.execute(update(ActionToken).where(ActionToken.user_id == user.id, ActionToken.kind == "password_reset", ActionToken.used_at.is_(None)).values(used_at=now))
    await db.commit()
    return {"status": "password_updated"}


# ---------------------------------------------------------------- Google sign-in


def safe_redirect_path(value: str | None) -> str:
    """Only same-site relative paths, so the flow cannot be used as an open redirect."""
    if not value or len(value) > 500:
        return "/app"
    parsed = urlsplit(value)
    if not value.startswith("/") or value.startswith("//") or "\\" in value or parsed.scheme or parsed.netloc:
        return "/app"
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return "/app"
    return value


def _google_error(code: str) -> RedirectResponse:
    response = RedirectResponse(_frontend(f"/auth/callback#error={quote(code)}"), status_code=302)
    response.delete_cookie(OAUTH_COOKIE, path=f"{get_settings().api_prefix}/auth/google")
    response.headers["Cache-Control"] = "no-store"
    return response


def google_enabled() -> bool:
    settings = get_settings()
    return bool(settings.google_client_id and settings.google_client_secret)


@router.get("/auth/providers")
async def auth_providers(response: Response) -> dict[str, bool]:
    """Which sign-in methods this deployment offers, so the UI never shows a dead button."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return {"password": True, "google": google_enabled()}


@router.get("/auth/google/start")
async def google_start(redirect: str | None = None, db: AsyncSession = Depends(get_db)) -> RedirectResponse:
    settings = get_settings()
    if not google_enabled():
        # A browser navigation, not an API call: send the person back to a readable message.
        return _google_error("google_unavailable")
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    db.add(OAuthState(state_hash=hash_token(state), nonce=nonce, redirect_to=safe_redirect_path(redirect), expires_at=_now() + OAUTH_STATE_TTL))
    await db.commit()
    response = RedirectResponse(google_oidc.authorization_url(state, nonce, settings), status_code=302)
    # Binds the flow to this browser, preventing login CSRF with an attacker's callback URL.
    response.set_cookie(OAUTH_COOKIE, state, max_age=int(OAUTH_STATE_TTL.total_seconds()), path=f"{settings.api_prefix}/auth/google", httponly=True, secure=settings.is_production, samesite="lax")
    response.headers["Cache-Control"] = "no-store"
    return response


def _google_name(raw: object, email: str) -> str:
    """Google's display name, kept only if it is a plain name (no emoji or symbols)."""
    for candidate in (str(raw or ""), email.split("@", 1)[0].replace(".", " ").replace("_", " ")):
        try:
            return person_name(candidate)
        except ValueError:
            continue
    return "Twual Runner"


async def _google_user(db: AsyncSession, claims: dict) -> User:
    sub = str(claims["sub"])
    try:
        email = strict_email(str(claims["email"]))
    except ValueError:
        raise google_oidc.GoogleAuthError("unsupported_email") from None
    user = await db.scalar(select(User).where(User.google_sub == sub))
    if user is None:
        user = await db.scalar(select(User).where(User.email == email))
        if user is not None:
            if user.google_sub and user.google_sub != sub:
                raise google_oidc.GoogleAuthError("account_conflict")
            if user.deleted_at is None and not user.email_verified and user.password_hash:
                # The existing password was set by someone who never proved they own this inbox.
                # Drop it so a pre-registered account cannot be used to take over the Google user.
                user.password_hash = None
                user.token_version = int(user.token_version or 0) + 1
            user.google_sub = sub
    if user is not None and user.deleted_at is not None:
        raise google_oidc.GoogleAuthError("account_disabled")
    if user is None:
        now = _now()
        name = _google_name(claims.get("name"), email)
        user = User(email=email, full_name=name, google_sub=sub, email_verified=True, avatar_url=(str(claims["picture"])[:800] if claims.get("picture") else None), terms_accepted_at=now, privacy_accepted_at=now, token_version=0)
        db.add(user)
        await db.flush()
        db.add(RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={}))
    user.email_verified = True
    if not user.avatar_url and claims.get("picture"):
        user.avatar_url = str(claims["picture"])[:800]
    promote_if_admin(user)
    return user


@router.get("/auth/google/callback")
async def google_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None, db: AsyncSession = Depends(get_db)) -> RedirectResponse:
    if error:
        return _google_error("access_denied" if error == "access_denied" else "google_error")
    if not code or not state:
        return _google_error("invalid_request")
    record = await db.scalar(select(OAuthState).where(OAuthState.state_hash == hash_token(state)))
    cookie = request.cookies.get(OAUTH_COOKIE, "")
    if not record or record.used_at or is_expired(record.expires_at) or not secrets.compare_digest(cookie.encode(), state.encode()):
        return _google_error("invalid_state")
    # Claim the state atomically; it is single-use even if the rest of the flow fails.
    claimed = await db.execute(update(OAuthState).where(OAuthState.id == record.id, OAuthState.used_at.is_(None)).values(used_at=_now()))
    await db.commit()
    if claimed.rowcount != 1:
        return _google_error("invalid_state")
    await db.refresh(record)
    try:
        id_token = await google_oidc.exchange_code(code, state)
        claims = google_oidc.verify_id_token(id_token, record.nonce)
        user = await _google_user(db, claims)
    except google_oidc.GoogleAuthError as exc:
        await db.rollback()
        return _google_error(exc.code)
    except IntegrityError:
        await db.rollback()
        return _google_error("account_conflict")
    if user.suspended_at is not None:
        await db.rollback()
        return _google_error("account_suspended")
    await send_welcome_once(db, user)
    raw = secrets.token_urlsafe(32)
    record.exchange_code_hash = hash_token(raw)
    record.user_id = user.id
    await db.commit()
    redirect_to = safe_redirect_path(record.redirect_to)
    response = RedirectResponse(_frontend(f"/auth/callback#code={quote(raw)}&redirect={quote(redirect_to, safe='')}"), status_code=302)
    response.delete_cookie(OAUTH_COOKIE, path=f"{get_settings().api_prefix}/auth/google")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/auth/google/exchange", response_model=TokenResponse)
async def google_exchange(payload: GoogleExchangeRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    record = await db.scalar(select(OAuthState).where(OAuthState.exchange_code_hash == hash_token(payload.code)))
    issued_at = record.used_at if record else None
    if issued_at is not None and issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=timezone.utc)
    if not record or issued_at is None or _now() - issued_at > OAUTH_EXCHANGE_TTL:
        raise HTTPException(status_code=400, detail="Invalid or expired sign-in code")
    # Spend the code atomically before issuing tokens so it can never be exchanged twice.
    spent = await db.execute(update(OAuthState).where(OAuthState.id == record.id, OAuthState.exchange_code_hash == hash_token(payload.code)).values(exchange_code_hash=None, expires_at=_now()))
    await db.commit()
    user = await _active_user(db, record.user_id) if spent.rowcount == 1 else None
    if not user:
        raise HTTPException(status_code=400, detail="Invalid or expired sign-in code")
    return _pair(user)
