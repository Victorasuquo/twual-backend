from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Twual API"
    app_env: str = "development"
    api_prefix: str = "/api/v1"
    database_url: str = "sqlite+aiosqlite:///./twual.db"
    mongodb_url: str = ""
    mongodb_database: str = "twual_ingestion"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "dev-only-secret-change-this-before-deployment-1234567890"
    jwt_issuer: str = "twual-api"
    access_token_minutes: int = 15
    refresh_token_days: int = 30
    frontend_url: str = "http://localhost:5173"
    cors_origins: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    # Public URL of this API (used to build the Google OAuth redirect URI and email links to the API).
    public_api_url: str = "http://localhost:8000"
    # Comma-separated emails promoted to admin when they sign in with a verified email.
    admin_emails: str = ""
    # Only ever honoured with SQLite: return verification/reset tokens in API responses for local testing.
    expose_dev_tokens: bool = False
    metrics_token: str = ""
    # Comma-separated proxy IPs/CIDRs whose X-Forwarded-For is trusted (the AWS ALB). "*" trusts any.
    forwarded_allow_ips: str = ""
    auth_rate_limit_per_minute: int = 10
    google_sheets_spreadsheet_id: str = "1KRHz5ZixOpoAl_iWQhm6RsAXXe5itJxVf-nyw6BCojM"
    google_sheets_source_url: str = "https://docs.google.com/spreadsheets/d/1KRHz5ZixOpoAl_iWQhm6RsAXXe5itJxVf-nyw6BCojM/edit?usp=sharing"
    google_sheets_opportunities_tab: str = "Opportunities"
    google_sheets_sync_enabled: bool = True
    google_sheets_request_timeout_seconds: float = 20.0
    site_metrics_sheet_name: str = "Website Metrics"
    site_metrics_range: str = "B23:B200"
    paystack_secret_key: str = ""
    paystack_public_key: str = ""
    paystack_plus_plan_code: str = ""  # legacy name; PAYSTACK_PRO_PLAN_CODE takes precedence
    paystack_plus_amount: int = 99900
    paystack_pro_plan_code: str = ""
    paystack_pro_amount: int = 99900  # kobo: N999.00 a month
    # Yearly NGN: 12 months less 5% (N999 x 12 x 0.95 = N11,389.00).
    paystack_pro_yearly_plan_code: str = ""
    paystack_pro_yearly_amount: int = 1138900
    # USD prices (cents). Paystack must approve the merchant for USD; both codes or neither.
    paystack_pro_usd_plan_code: str = ""
    paystack_pro_usd_amount: int = 99  # $0.99 a month
    paystack_pro_usd_yearly_plan_code: str = ""
    paystack_pro_usd_yearly_amount: int = 1129  # $0.99 x 12 x 0.95 = $11.29
    paystack_currency: str = "NGN"
    paystack_callback_url: str = ""
    paystack_webhook_url: str = ""
    paystack_request_timeout_seconds: float = 20.0
    # Flutterwave: the second payment provider. Amounts are the same catalogue as Paystack;
    # each Flutterwave payment plan (dashboard -> Payment plans) has its own numeric id.
    flutterwave_secret_key: str = ""
    flutterwave_public_key: str = ""
    flutterwave_secret_hash: str = ""  # Settings -> Webhooks "Secret hash"; sent back as verif-hash
    flutterwave_pro_plan_id: str = ""
    flutterwave_pro_yearly_plan_id: str = ""
    flutterwave_pro_usd_plan_id: str = ""
    flutterwave_pro_usd_yearly_plan_id: str = ""
    flutterwave_callback_url: str = ""
    flutterwave_request_timeout_seconds: float = 20.0
    # Checkout order: the first healthy configured provider takes new checkouts; the next is the
    # backup. Webhooks, renewals, verification and cancellation work for every configured
    # provider whether or not it is listed here, so existing subscriptions keep renewing.
    payment_providers: str = "paystack,flutterwave"
    # Twual is a product of this company: both checkouts say "billed by" it, and it is the name
    # Runners may see on their bank statement. BILLING_LOGO_URL defaults to the Twual app icon.
    billing_company_name: str = "Lumicoria"
    # Production refuses test-mode payment keys: a test checkout "paid" with a test card would
    # otherwise grant real Pro. Set true only on a staging deployment that runs APP_ENV=production.
    payment_allow_test_keys: bool = False
    billing_logo_url: str = ""
    # Circuit breaker: after this many consecutive checkout failures a provider is skipped (the
    # backup goes first) for the cooldown, then tried again.
    payment_failover_threshold: int = 3
    payment_failover_cooldown_seconds: int = 120
    billing_reconciliation_enabled: bool = True
    billing_webhook_processing_enabled: bool = True
    resend_api_key: str = ""
    resend_from_email: str = "Twual <hello@twual.com>"
    resend_notifications_from_email: str = "Twual <notifications@notify.twual.com>"
    resend_reply_to: str = "hello@twual.com"
    # Comma-separated sender domains allowed in production (subdomains included).
    resend_allowed_domains: str = "twual.com"
    # Signs one-click unsubscribe links; defaults to a value derived from JWT_SECRET.
    unsubscribe_secret: str = ""
    free_daily_opportunity_limit: int = 5
    mongo_server_selection_timeout_ms: int = 5000
    mongo_max_pool_size: int = 20
    mongo_min_pool_size: int = 2
    require_remote_databases: bool = False
    storage_endpoint_url: str = ""
    storage_bucket: str = "twual-private"
    storage_region: str = "auto"
    storage_access_key: str = ""
    storage_secret_key: str = ""
    storage_required: bool = False
    # Cloudflare R2 public bucket for logos and banners, served from a custom domain.
    storage_public_bucket: str = "twual-public"
    storage_public_base_url: str = ""
    upload_dir: str = "uploads"
    rate_limit_enabled: bool = True
    rate_limit_per_minute: int = 120
    log_level: str = "INFO"
    error_tracking_dsn: str = ""
    error_tracking_sample_rate: float = 0.05
    metrics_enabled: bool = True
    clamav_host: str = ""
    clamav_port: int = 3310
    malware_scanning_required: bool = False
    retention_email_delivery_days: int = 365
    retention_snapshot_days: int = 180
    retention_action_token_days: int = 2
    backup_manifest_key: str = "ops/backup-manifest.json"
    backup_max_age_hours: int = 26
    backups_required: bool = False

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalise_app_env(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def is_development(self) -> bool:
        return self.app_env.lower() == "development"

    @property
    def uses_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def admin_email_set(self) -> set[str]:
        return {item.strip().lower() for item in self.admin_emails.split(",") if item.strip()}


PAYMENT_PROVIDER_NAMES = ("paystack", "flutterwave")


def payment_provider_order(current: Settings) -> list[str]:
    """PAYMENT_PROVIDERS as a de-duplicated list of known provider names, in preference order."""
    order: list[str] = []
    for name in (current.payment_providers or "").split(","):
        name = name.strip().lower()
        if name in PAYMENT_PROVIDER_NAMES and name not in order:
            order.append(name)
    return order


def validate_payment_config(current: Settings) -> None:
    """Production billing: at least one listed provider takes checkouts, and every provider with
    a secret key is complete (a half-configured backup would fail at the worst moment)."""
    unknown = [n.strip() for n in (current.payment_providers or "").split(",") if n.strip() and n.strip().lower() not in PAYMENT_PROVIDER_NAMES]
    if unknown:
        raise RuntimeError(f"PAYMENT_PROVIDERS has unknown providers: {', '.join(unknown)}")
    configured = {"paystack": bool(current.paystack_secret_key), "flutterwave": bool(current.flutterwave_secret_key)}
    if not current.payment_allow_test_keys:
        if configured["paystack"] and not current.paystack_secret_key.startswith("sk_live_"):
            raise RuntimeError("Production requires a live PAYSTACK_SECRET_KEY (sk_live_...); test keys would grant Pro for test cards. Set PAYMENT_ALLOW_TEST_KEYS=true only on staging")
        if configured["flutterwave"] and (not current.flutterwave_secret_key.startswith("FLWSECK-") or "TEST" in current.flutterwave_secret_key.upper()):
            raise RuntimeError("Production requires a live FLUTTERWAVE_SECRET_KEY (FLWSECK-...); test keys would grant Pro for test cards. Set PAYMENT_ALLOW_TEST_KEYS=true only on staging")
    if not any(configured[name] for name in payment_provider_order(current)):
        raise RuntimeError("Production requires PAYSTACK_SECRET_KEY or FLUTTERWAVE_SECRET_KEY for a provider listed in PAYMENT_PROVIDERS")
    if configured["paystack"]:
        if not (current.paystack_pro_plan_code or current.paystack_plus_plan_code):
            raise RuntimeError("Production requires PAYSTACK_PRO_PLAN_CODE for the Twual Pro plan")
        if not current.paystack_pro_yearly_plan_code:
            raise RuntimeError("Production requires PAYSTACK_PRO_YEARLY_PLAN_CODE for yearly Twual Pro")
        if bool(current.paystack_pro_usd_plan_code) != bool(current.paystack_pro_usd_yearly_plan_code):
            raise RuntimeError("Set both PAYSTACK_PRO_USD_PLAN_CODE and PAYSTACK_PRO_USD_YEARLY_PLAN_CODE, or neither")
    if configured["flutterwave"]:
        if len(current.flutterwave_secret_hash) < 32:
            raise RuntimeError("Production requires FLUTTERWAVE_SECRET_HASH (32+ random characters) to verify Flutterwave webhooks")
        if not current.flutterwave_pro_plan_id:
            raise RuntimeError("Production requires FLUTTERWAVE_PRO_PLAN_ID for the Twual Pro plan")
        if not current.flutterwave_pro_yearly_plan_id:
            raise RuntimeError("Production requires FLUTTERWAVE_PRO_YEARLY_PLAN_ID for yearly Twual Pro")
        if bool(current.flutterwave_pro_usd_plan_id) != bool(current.flutterwave_pro_usd_yearly_plan_id):
            raise RuntimeError("Set both FLUTTERWAVE_PRO_USD_PLAN_ID and FLUTTERWAVE_PRO_USD_YEARLY_PLAN_ID, or neither")
    elif current.flutterwave_secret_hash or current.flutterwave_pro_plan_id:
        raise RuntimeError("Flutterwave settings are present but FLUTTERWAVE_SECRET_KEY is missing")


@lru_cache
def get_settings() -> Settings:
    return Settings()


# Values that must never reach production as JWT_SECRET (.env.example, docs, and code defaults).
PLACEHOLDER_SECRETS = {
    "dev-only-secret-change-this-before-deployment-1234567890",
    "replace-with-a-long-random-secret",
    "change-me",
    "changeme",
    "secret",
    "jwt-secret",
}
_PLACEHOLDER_MARKERS = ("dev-only", "replace-with", "change-this", "changeme", "change-me", "placeholder", "example")


def jwt_secret_is_weak(secret: str) -> bool:
    lowered = secret.strip().lower()
    if len(secret) < 64 or lowered in PLACEHOLDER_SECRETS:
        return True
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return True
    return len(set(secret)) < 10  # "aaaa..." or similar low-entropy values


def _email_domain(value: str) -> str:
    """Domain of a sender such as 'Twual <hello@twual.com>' or 'hello@twual.com'."""
    address = value.strip()
    if "<" in address and address.endswith(">"):
        address = address[address.rindex("<") + 1 : -1]
    return address.rsplit("@", 1)[-1].strip().lower() if "@" in address else ""


def _domain_allowed(domain: str, allowed: str) -> bool:
    candidates = {item.strip().lower().lstrip(".") for item in allowed.split(",") if item.strip()}
    return bool(domain) and any(domain == item or domain.endswith(f".{item}") for item in candidates)


def _is_https_url(value: str) -> bool:
    parsed = urlsplit(value.strip())
    return parsed.scheme == "https" and bool(parsed.hostname) and parsed.hostname not in {"localhost", "127.0.0.1"}


def validate_production_config(settings: Settings | None = None) -> None:
    """Fail fast on unsafe production configuration.

    Provider credentials are deliberately validated at process start instead of
    silently downgrading to local adapters in a production deployment.
    """
    current = settings or get_settings()
    # A real database with an implicit APP_ENV is almost always a misconfigured deploy that
    # would otherwise run with development behaviour (create_all, open CORS, dev tokens).
    if not current.uses_sqlite and "app_env" not in current.model_fields_set:
        raise RuntimeError("APP_ENV must be set explicitly when DATABASE_URL is not SQLite")
    if current.expose_dev_tokens and not current.uses_sqlite:
        raise RuntimeError("EXPOSE_DEV_TOKENS is only allowed with a SQLite DATABASE_URL")
    if current.rate_limit_enabled and current.rate_limit_per_minute < 10:
        raise RuntimeError("RATE_LIMIT_PER_MINUTE must be at least 10")
    if current.google_client_id and not current.google_client_secret:
        raise RuntimeError("GOOGLE_CLIENT_SECRET is required when GOOGLE_CLIENT_ID is set")
    if not current.uses_sqlite and jwt_secret_is_weak(current.jwt_secret):
        raise RuntimeError("A random JWT_SECRET of at least 64 characters is required outside SQLite development")
    remote_mode = current.is_production or current.require_remote_databases
    if not remote_mode:
        return
    if not current.database_url.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")):
        raise RuntimeError("Production requires a Supabase/Postgres DATABASE_URL")
    if not current.mongodb_url:
        raise RuntimeError("Production requires MONGODB_URL")
    if not current.redis_url or current.redis_url.startswith(("redis://localhost", "redis://127.0.0.1")):
        raise RuntimeError("Production requires a managed REDIS_URL")
    if jwt_secret_is_weak(current.jwt_secret):
        raise RuntimeError("Production requires a random JWT_SECRET of at least 64 characters (not a placeholder)")
    if not _is_https_url(current.frontend_url):
        raise RuntimeError("Production requires an https FRONTEND_URL")
    if not _is_https_url(current.public_api_url):
        raise RuntimeError("Production requires an https PUBLIC_API_URL")
    if not all((current.storage_bucket, current.storage_access_key, current.storage_secret_key)):
        raise RuntimeError("Production requires private object-storage credentials")
    if not current.resend_api_key:
        raise RuntimeError("Production requires RESEND_API_KEY for transactional email")
    for name in ("resend_from_email", "resend_notifications_from_email"):
        if not _domain_allowed(_email_domain(getattr(current, name)), current.resend_allowed_domains):
            raise RuntimeError(f"{name.upper()} must send from {current.resend_allowed_domains} (or set RESEND_ALLOWED_DOMAINS)")
    validate_payment_config(current)
    if current.metrics_enabled and not current.metrics_token:
        raise RuntimeError("Production requires METRICS_TOKEN when METRICS_ENABLED is true")
    if not current.clamav_host:
        raise RuntimeError("Production requires CLAMAV_HOST for upload malware scanning")
    if current.backups_required and not current.backup_manifest_key:
        raise RuntimeError("Production requires BACKUP_MANIFEST_KEY when backup verification is enabled")


def configured_cors_origins(settings: Settings | None = None) -> list[str]:
    current = settings or get_settings()
    values = [current.frontend_url, *(item.strip() for item in current.cors_origins.split(","))]
    if current.is_development:
        # Local Vite origins are only ever allowed in development.
        values += ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:5174", "http://127.0.0.1:5174"]
    else:
        values = [item for item in values if item.startswith("https://")]
    return list(dict.fromkeys(item.rstrip("/") for item in values if item))
