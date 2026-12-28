import hashlib
from datetime import datetime, timezone

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import get_db
from ..models import (
    ActionToken,
    RunnerProfile,
    User,
)
from ..schemas import (
    ActionTokenRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
)
from ..security import (
    create_access_token,
    create_refresh_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from .common import (
    is_expired,
    issue_action_token,
)

router = APIRouter()


@router.post("/auth/register", response_model=TokenResponse, status_code=201)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    existing = await db.scalar(select(User).where(User.email == payload.email.lower()))
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    user = User(email=payload.email.lower(), full_name=payload.full_name, password_hash=hash_password(payload.password))
    db.add(user)
    await db.flush()
    db.add(RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={}))
    verification_token = issue_action_token(user.id, "email_verification", db)
    await db.commit()
    return TokenResponse(
        access_token=create_access_token(user.id, user.role),
        refresh_token=create_refresh_token(user.id, user.role),
        verification_token=verification_token if get_settings().app_env == "development" else None,
    )


@router.post("/auth/login", response_model=TokenResponse)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    user = await db.scalar(select(User).where(User.email == payload.email.lower()))
    if not user or not user.password_hash or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return TokenResponse(access_token=create_access_token(user.id, user.role), refresh_token=create_refresh_token(user.id, user.role))


@router.post("/auth/refresh", response_model=TokenResponse)
async def refresh(payload: RefreshRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    try:
        claims = decode_access_token(payload.refresh_token)
        if claims.get("type") != "refresh":
            raise ValueError("wrong token type")
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid refresh token") from exc
    user = await db.get(User, claims.get("sub"))
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return TokenResponse(access_token=create_access_token(user.id, user.role), refresh_token=create_refresh_token(user.id, user.role))


@router.post("/auth/verify-email")
async def verify_email(payload: ActionTokenRequest, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    token_hash = hashlib.sha256(payload.token.encode()).hexdigest()
    token = await db.scalar(select(ActionToken).where(ActionToken.token_hash == token_hash, ActionToken.kind == "email_verification"))
    if not token or token.used_at or is_expired(token.expires_at):
        raise HTTPException(status_code=400, detail="Invalid or expired verification token")
    user = await db.get(User, token.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.email_verified = True
    token.used_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "verified"}


@router.post("/auth/request-password-reset")
async def request_password_reset(payload: dict[str, str], db: AsyncSession = Depends(get_db)) -> dict[str, str | None]:
    user = await db.scalar(select(User).where(User.email == payload.get("email", "").lower()))
    response: dict[str, str | None] = {"status": "accepted", "reset_token": None}
    if user:
        response["reset_token"] = issue_action_token(user.id, "password_reset", db) if get_settings().app_env == "development" else None
        await db.commit()
    return response


@router.post("/auth/confirm-password-reset")
async def confirm_password_reset(payload: dict[str, str], db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    token_hash = hashlib.sha256(payload.get("token", "").encode()).hexdigest()
    action = await db.scalar(select(ActionToken).where(ActionToken.token_hash == token_hash, ActionToken.kind == "password_reset"))
    if not action or action.used_at or is_expired(action.expires_at):
        raise HTTPException(status_code=400, detail="Invalid or expired reset token")
    user = await db.get(User, action.user_id)
    if not user or len(payload.get("password", "")) < 8:
        raise HTTPException(status_code=400, detail="A valid password is required")
    user.password_hash = hash_password(payload["password"])
    action.used_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "password_updated"}


@router.get("/auth/google/start")
async def google_start() -> dict[str, str]:
    """Expose an explicit configuration boundary until Google credentials are supplied."""
    from .config import get_settings

    settings = get_settings()
    if not settings.google_client_id:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured")
    return {"status": "configured", "message": "Complete the server-side OIDC callback configuration before launch"}
