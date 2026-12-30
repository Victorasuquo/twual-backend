import pytest

from app.config import Settings, validate_production_config
from app.storage import validate_storage_key


def production_settings(**overrides) -> Settings:
    values = {
        "app_env": "production",
        "database_url": "postgresql://user:pass@db.example.com/twual",
        "mongodb_url": "mongodb+srv://user:pass@cluster.example.com/twual",
        "redis_url": "rediss://redis.example.com:6380/0",
        "jwt_secret": "Zq8-vR3_pL7xK2mN9bT4wY6cH1dF5gJ0sA8eU3iO7nM2kQ4rV9zX1yW6tB5pC3hL",
        "frontend_url": "https://twual.com",
        "public_api_url": "https://api.twual.com",
        "paystack_pro_plan_code": "PLN_test",
        "paystack_pro_yearly_plan_code": "PLN_test_year",
        "metrics_token": "metrics-token-value",
        "storage_bucket": "twual-private",
        "storage_access_key": "access",
        "storage_secret_key": "secret",
        "resend_api_key": "re_test",
        "paystack_secret_key": "sk_live_test_fixture",
        "clamav_host": "clamav.example.com",
    }
    values.update(overrides)
    return Settings(**values)


def test_production_config_requires_remote_services() -> None:
    validate_production_config(production_settings())

    with pytest.raises(RuntimeError, match="MONGODB_URL"):
        validate_production_config(production_settings(mongodb_url=""))


def test_storage_keys_reject_traversal() -> None:
    assert validate_storage_key("users/runner/resume.pdf") == "users/runner/resume.pdf"
    with pytest.raises(ValueError):
        validate_storage_key("../resume.pdf")
