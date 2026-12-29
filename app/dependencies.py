from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_db
from .models import User
from .security import decode_access_token

bearer = HTTPBearer(auto_error=False)


async def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: AsyncSession = Depends(get_db),
) -> User:
    if not credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = str(UUID(payload["sub"]))
    except (KeyError, ValueError, TypeError, jwt.PyJWTError) as exc:
        raise HTTPException(status_code=401, detail="Invalid access token") from exc
    user = await db.scalar(select(User).where(User.id == user_id))
    # One message for every rejection so a token cannot be used to probe account state.
    if not user or user.deleted_at is not None or int(user.token_version or 0) != payload["ver"]:
        raise HTTPException(status_code=401, detail="Invalid access token")
    if user.suspended_at is not None:
        raise HTTPException(status_code=403, detail=SUSPENDED_DETAIL)
    return user


SUSPENDED_DETAIL = "This account is suspended. Contact hello@twual.com if you think this is a mistake."


async def admin_user(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user
