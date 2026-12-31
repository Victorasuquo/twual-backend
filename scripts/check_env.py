"""Check a production settings file before deploying. Never prints a secret.

    python scripts/check_env.py                     # checks .env.production
    python scripts/check_env.py --env-file other.env
    python scripts/check_env.py --connect           # also connects to every service

Without --connect it lists every missing or unsafe value (the API's own startup check stops at
the first). With --connect it also tries Postgres, MongoDB, Redis, both R2 buckets, Resend and
the payment plans, from this computer. Services that only accept connections from AWS (a
firewall or IP allow-list) fail here and pass from the deployed API: that is expected.
Exit code 1 when something must be fixed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]

OK, WARN, FAIL = "ok  ", "warn", "FAIL"


def load(path: Path) -> None:
    """Make the file the only source of settings (overrides the shell and ./.env)."""
    if not path.exists():
        sys.exit(f"{path} does not exist")
    values = {key: value or "" for key, value in dotenv_values(path).items()}
    os.environ.update(values)
    os.chdir("/")  # so pydantic-settings does not also read ./.env


def report(rows: list[tuple[str, str, str]]) -> int:
    failures = 0
    for status, name, message in rows:
        print(f"  [{status}] {name}: {message}")
        failures += status == FAIL
    return failures


def static_checks() -> list[tuple[str, str, str]]:
    from app.config import (
        _is_https_url,
        get_settings,
        jwt_secret_is_weak,
        payment_provider_order,
        validate_payment_config,
    )

    s = get_settings()
    rows: list[tuple[str, str, str]] = []

    def need(ok: bool, name: str, good: str, bad: str, level: str = FAIL) -> None:
        rows.append((OK, name, good) if ok else (level, name, bad))

    need(s.app_env == "production", "APP_ENV", "production", f"is '{s.app_env}', must be production")
    need(s.database_url.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")), "DATABASE_URL", "Postgres URL set", "missing or not a Postgres URL (Supabase -> Connect -> Transaction pooler)")
    if s.database_url.startswith(("postgres", "postgresql")):
        need("sslmode=require" in s.database_url, "DATABASE_URL", "uses TLS", "add ?sslmode=require to the end", WARN)
    need(s.mongodb_url.startswith(("mongodb://", "mongodb+srv://")), "MONGODB_URL", "set", "missing (Atlas -> Connect -> Drivers)")
    need(bool(s.redis_url) and not s.redis_url.startswith(("redis://localhost", "redis://127.0.0.1")), "REDIS_URL", "set", "missing or points at localhost")
    if s.redis_url.startswith("redis://redis:"):
        rows.append((OK, "REDIS_URL", "Redis on the server's private Docker network (docker-compose.prod.yml)"))
    elif s.redis_url and not s.redis_url.startswith("rediss://"):
        rows.append((WARN, "REDIS_URL", "not TLS: use rediss:// for a Redis outside this server"))
    need(not jwt_secret_is_weak(s.jwt_secret), "JWT_SECRET", "strong", "missing or weak (64+ random characters)")
    need(_is_https_url(s.frontend_url), "FRONTEND_URL", s.frontend_url, "must be an https address")
    need(_is_https_url(s.public_api_url), "PUBLIC_API_URL", s.public_api_url, "must be an https address")
    need(bool(s.storage_endpoint_url), "STORAGE_ENDPOINT_URL", "set", "missing (https://<account-id>.r2.cloudflarestorage.com)")
    need(bool(s.storage_access_key and s.storage_secret_key), "STORAGE_ACCESS_KEY / STORAGE_SECRET_KEY", "set", "missing (R2 -> Manage API tokens)")
    need(_is_https_url(s.storage_public_base_url), "STORAGE_PUBLIC_BASE_URL", s.storage_public_base_url, "missing: logos, banners and profile photos will not load (R2 public bucket custom domain)", WARN)
    need(s.resend_api_key.startswith("re_"), "RESEND_API_KEY", "set", "missing (Resend -> API Keys)")
    need(bool(s.admin_email_set), "ADMIN_EMAILS", f"{len(s.admin_email_set)} admin email(s)", "empty: nobody becomes admin (or run the create-admin task)", WARN)
    need(bool(s.forwarded_allow_ips), "FORWARDED_ALLOW_IPS", "set", "empty: rate limits see the load balancer, not the visitor (use your VPC CIDR)", WARN)
    need(bool(s.clamav_host), "CLAMAV_HOST", s.clamav_host or "", "missing")
    need(not s.metrics_enabled or bool(s.metrics_token), "METRICS_TOKEN", "set", "missing while METRICS_ENABLED=true")
    need(bool(s.google_client_id) == bool(s.google_client_secret), "GOOGLE_CLIENT_ID / SECRET", "Google sign-in on" if s.google_client_id else "Google sign-in off", "set both or neither")
    try:
        validate_payment_config(s)
        order = [name for name in payment_provider_order(s) if (s.paystack_secret_key if name == "paystack" else s.flutterwave_secret_key)]
        rows.append((OK, "Payments", f"checkout order: {', '.join(order)}"))
    except RuntimeError as exc:
        rows.append((FAIL, "Payments", str(exc)))
    return rows


async def connection_checks() -> list[tuple[str, str, str]]:
    from app.config import get_settings

    s = get_settings()
    rows: list[tuple[str, str, str]] = []

    async def attempt(name: str, work) -> None:
        try:
            message = await asyncio.wait_for(work(), timeout=20)
            rows.append((OK, name, message or "connected"))
        except Exception as exc:  # noqa: BLE001 - report every failure, never the secret
            rows.append((FAIL, name, f"{type(exc).__name__}: {str(exc)[:160]}"))

    async def postgres():
        from sqlalchemy import text

        from app.db import engine

        async with engine.connect() as connection:
            version = await connection.scalar(text("select version()"))
        await engine.dispose()
        return str(version).split(",")[0]

    async def mongo():
        from motor.motor_asyncio import AsyncIOMotorClient

        client = AsyncIOMotorClient(s.mongodb_url, serverSelectionTimeoutMS=8000)
        await client.admin.command("ping")
        client.close()

    async def redis():
        from redis.asyncio import from_url

        client = from_url(s.redis_url)
        await client.ping()
        await client.aclose()

    def bucket(name: str):
        async def check():
            import boto3

            client = boto3.client("s3", endpoint_url=s.storage_endpoint_url or None, aws_access_key_id=s.storage_access_key, aws_secret_access_key=s.storage_secret_key, region_name=s.storage_region)
            await asyncio.to_thread(client.head_bucket, Bucket=name)
            return f"bucket {name} reachable"
        return check

    async def resend():
        import httpx

        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get("https://api.resend.com/domains", headers={"Authorization": f"Bearer {s.resend_api_key}"})
        restricted = "restricted to only send" in response.text.lower()
        if response.status_code == 401 and not restricted:
            raise RuntimeError("API key rejected")
        if response.status_code == 403 or restricted:
            return "key works (sending-only key: cannot list domains, check them in the dashboard)"
        response.raise_for_status()
        domains = {item.get("name"): item.get("status") for item in response.json().get("data", [])}
        needed = {address.rsplit("@", 1)[-1].rstrip(">").lower() for address in (s.resend_from_email, s.resend_notifications_from_email)}
        missing = [domain for domain in needed if domains.get(domain) != "verified"]
        if missing:
            raise RuntimeError(f"not verified in Resend: {', '.join(missing)} (found: {domains or 'none'})")
        return f"verified: {', '.join(sorted(needed))}"

    async def plans():
        from app.billing import CURRENCIES, INTERVALS, Price
        from app.payments import _plan_problems, client_for, provider_configured

        amounts = {("month", "NGN"): s.paystack_pro_amount, ("year", "NGN"): s.paystack_pro_yearly_amount, ("month", "USD"): s.paystack_pro_usd_amount, ("year", "USD"): s.paystack_pro_usd_yearly_amount}
        ids = {
            "paystack": {("month", "NGN"): s.paystack_pro_plan_code or s.paystack_plus_plan_code, ("year", "NGN"): s.paystack_pro_yearly_plan_code, ("month", "USD"): s.paystack_pro_usd_plan_code, ("year", "USD"): s.paystack_pro_usd_yearly_plan_code},
            "flutterwave": {("month", "NGN"): s.flutterwave_pro_plan_id, ("year", "NGN"): s.flutterwave_pro_yearly_plan_id, ("month", "USD"): s.flutterwave_pro_usd_plan_id, ("year", "USD"): s.flutterwave_pro_usd_yearly_plan_id},
        }
        problems, checked = [], 0
        for provider, plan_ids in ids.items():
            if not provider_configured(provider):
                continue
            for currency in CURRENCIES:
                for interval in INTERVALS:
                    plan_id = plan_ids[(interval, currency)]
                    if not plan_id:
                        continue
                    price = Price("twual_pro", interval, currency, int(amounts[(interval, currency)]), None, True)
                    _, issues = _plan_problems(provider, price, await client_for(provider).fetch_plan(plan_id))
                    checked += 1
                    problems += [f"{provider} {interval} {currency}: {issue}" for issue in issues]
        if problems:
            raise RuntimeError("; ".join(problems))
        return f"{checked} plan(s) match Twual's prices"

    await attempt("Postgres (Supabase)", postgres)
    await attempt("MongoDB (Atlas)", mongo)
    await attempt("Redis", redis)
    await attempt("R2 private bucket", bucket(s.storage_bucket))
    await attempt("R2 public bucket", bucket(s.storage_public_bucket))
    await attempt("Resend", resend)
    await attempt("Payment plans", plans)
    rows.append((WARN, "ClamAV", "not checked from here: it is only reachable inside AWS"))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", default=str(ROOT / ".env.production"))
    parser.add_argument("--connect", action="store_true", help="also connect to every service")
    args = parser.parse_args()
    load(Path(args.env_file).resolve())
    sys.path.insert(0, str(ROOT))

    print(f"Settings in {args.env_file}")
    failures = report(static_checks())
    if args.connect:
        print("\nConnections")
        failures += report(asyncio.run(connection_checks()))
    if not failures:
        from app.config import validate_production_config

        try:
            validate_production_config()
        except RuntimeError as exc:
            print(f"\n  [{FAIL}] API startup check: {exc}")
            failures += 1
    print(f"\n{'Ready to deploy.' if not failures else f'{failures} thing(s) to fix before deploying.'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
