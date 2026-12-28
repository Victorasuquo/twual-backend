"""Promote a user to admin, or create a new admin account.

Usage (uses DATABASE_URL and the app's async engine):

    python scripts/create_admin.py --email you@twual.com

If the user exists they are promoted (and their email marked verified). Otherwise a new
verified admin is created with a password entered at the prompt (never on the command line).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import select

from app.db import SessionLocal, engine
from app.models import RunnerProfile, User
from app.security import hash_password


def prompt_password() -> str:
    while True:
        first = getpass.getpass("New admin password (min 12 characters): ")
        if len(first) < 12 or len(first) > 128:
            print("Password must be 12-128 characters.", file=sys.stderr)
            continue
        if getpass.getpass("Repeat password: ") != first:
            print("Passwords did not match.", file=sys.stderr)
            continue
        return first


async def create_or_promote(email: str, full_name: str | None, password_reader=prompt_password) -> str:
    async with SessionLocal() as db:
        user = await db.scalar(select(User).where(User.email == email))
        if user is not None:
            if user.deleted_at is not None:
                raise SystemExit(f"{email} belongs to a deleted account; refusing to promote it.")
            user.role = "admin"
            user.email_verified = True
            await db.commit()
            return f"Promoted existing user {email} to admin."
        now = datetime.now(timezone.utc)
        user = User(email=email, full_name=full_name or email.split("@", 1)[0], password_hash=hash_password(password_reader()), role="admin", email_verified=True, terms_accepted_at=now, privacy_accepted_at=now, token_version=0)
        db.add(user)
        await db.flush()
        db.add(RunnerProfile(user_id=user.id, interests=[], skills=[], constraints={}))
        await db.commit()
        return f"Created admin {email}."


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", default=None, help="Full name for a newly created admin")
    args = parser.parse_args(argv)
    try:
        email = validate_email(args.email, check_deliverability=False).normalized.lower()
    except EmailNotValidError as exc:
        print(f"Invalid email: {exc}", file=sys.stderr)
        return 2
    try:
        print(await create_or_promote(email, args.name))
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
