from functools import lru_cache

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
    paystack_currency: str = "NGN"
    paystack_callback_url: str = ""
    paystack_webhook_url: str = ""
    paystack_request_timeout_seconds: float = 20.0
    billing_reconciliation_enabled: bool = True
    billing_webhook_processing_enabled: bool = True
    resend_api_key: str = ""
    resend_from_email: str = "Twual <hello@twual.com>"
    resend_notifications_from_email: str = "Twual <notifications@notify.twual.com>"
    resend_reply_to: str = "hello@twual.com"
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


@lru_cache
def get_settings() -> Settings:
    return Settings()


def validate_production_config(settings: Settings | None = None) -> None:
    """Fail fast on unsafe production configuration.

    Provider credentials are deliberately validated at process start instead of
    silently downgrading to local adapters in a production deployment.
    """
    current = settings or get_settings()
    production = current.app_env.lower() == "production"
    remote_mode = production or current.require_remote_databases
    if not remote_mode:
        return
    if not current.database_url.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")):
        raise RuntimeError("Production requires a Supabase/Postgres DATABASE_URL")
    if not current.mongodb_url:
        raise RuntimeError("Production requires MONGODB_URL")
    if not current.redis_url or current.redis_url.startswith("redis://localhost"):
        raise RuntimeError("Production requires a managed REDIS_URL")
    if len(current.jwt_secret) < 32 or current.jwt_secret.startswith("dev-only"):
        raise RuntimeError("Production requires a random JWT_SECRET of at least 32 characters")
    if (remote_mode or current.storage_required) and not all((current.storage_bucket, current.storage_access_key, current.storage_secret_key)):
        raise RuntimeError("Production requires private object-storage credentials")
    if remote_mode and not current.resend_api_key:
        raise RuntimeError("Production requires RESEND_API_KEY for transactional email")
    if remote_mode and not current.paystack_secret_key:
        raise RuntimeError("Production requires PAYSTACK_SECRET_KEY for billing webhooks")
    if remote_mode and not current.clamav_host:
        raise RuntimeError("Production requires CLAMAV_HOST for upload malware scanning")
    if remote_mode and current.backups_required and not current.backup_manifest_key:
        raise RuntimeError("Production requires BACKUP_MANIFEST_KEY when backup verification is enabled")
    if current.rate_limit_enabled and current.rate_limit_per_minute < 10:
        raise RuntimeError("RATE_LIMIT_PER_MINUTE must be at least 10")


def configured_cors_origins(settings: Settings | None = None) -> list[str]:
    current = settings or get_settings()
    # Keep the two local Vite origins available for development; production
    # deployments should set FRONTEND_URL/CORS_ORIGINS explicitly.
    values = [current.frontend_url, "http://127.0.0.1:5173", "http://127.0.0.1:5174", *(item.strip() for item in current.cors_origins.split(","))]
    return list(dict.fromkeys(item for item in values if item))
