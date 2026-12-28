import hashlib
import hmac
import re

import httpx

from .config import get_settings


def verify_paystack_signature(payload: bytes, signature: str | None) -> bool:
    secret = get_settings().paystack_secret_key
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), payload, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


async def initialize_paystack_transaction(email: str, user_id: str, plan_code: str | None = None) -> dict:
    settings = get_settings()
    return await PaystackProvider().initialize_transaction(
        email=email,
        amount=settings.paystack_plus_amount,
        currency=settings.paystack_currency,
        plan_code=plan_code or settings.paystack_plus_plan_code,
        metadata={"user_id": user_id, "product": "twual_plus"},
        callback_url=settings.paystack_callback_url or f"{settings.frontend_url.rstrip('/')}/app/billing/result",
    )


class PaystackProvider:
    """Small provider boundary so billing logic never depends on HTTP details."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        settings = get_settings()
        if not settings.paystack_secret_key:
            raise RuntimeError("PAYSTACK_SECRET_KEY is not configured")
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=settings.paystack_request_timeout_seconds)
        try:
            response = await client.request(method, f"https://api.paystack.co{path}", headers={"Authorization": f"Bearer {settings.paystack_secret_key}"}, **kwargs)
            response.raise_for_status()
            body = response.json()
            if not body.get("status", True):
                raise RuntimeError(body.get("message", "Paystack request failed"))
            return body.get("data", body)
        finally:
            if owns_client:
                await client.aclose()

    async def initialize_transaction(self, *, email: str, amount: int, currency: str, plan_code: str | None, metadata: dict, callback_url: str, reference: str | None = None) -> dict:
        payload = {"email": email, "amount": amount, "currency": currency, "metadata": metadata, "callback_url": callback_url}
        if plan_code:
            payload["plan"] = plan_code
        if reference:
            payload["reference"] = reference
        return await self._request("POST", "/transaction/initialize", json=payload)

    async def verify_transaction(self, reference: str) -> dict:
        return await self._request("GET", f"/transaction/verify/{reference}")

    async def cancel_subscription(self, subscription_code: str, email_token: str | None = None) -> dict:
        payload = {"code": subscription_code}
        if email_token:
            payload["token"] = email_token
        return await self._request("POST", "/subscription/disable", json=payload)

    async def enable_subscription(self, subscription_code: str, email_token: str | None = None) -> dict:
        payload = {"code": subscription_code}
        if email_token:
            payload["token"] = email_token
        return await self._request("POST", "/subscription/enable", json=payload)

    async def disable_subscription(self, subscription_code: str, email_token: str | None = None) -> dict:
        return await self.cancel_subscription(subscription_code, email_token)

    async def fetch_webhook_event(self, reference: str) -> dict:
        return await self.verify_transaction(reference)


async def initialize_paystack_transaction_legacy(email: str, user_id: str, plan_code: str | None = None) -> dict:
    settings = get_settings()
    if not settings.paystack_secret_key:
        raise RuntimeError("PAYSTACK_SECRET_KEY is not configured")
    plan = plan_code or settings.paystack_plus_plan_code
    payload = {
        "email": email,
        "amount": settings.paystack_plus_amount,
        "currency": settings.paystack_currency,
        "metadata": {"user_id": user_id, "product": "twual_plus"},
    }
    if plan:
        payload["plan"] = plan
    async with httpx.AsyncClient(timeout=settings.paystack_request_timeout_seconds) as client:
        response = await client.post("https://api.paystack.co/transaction/initialize", json=payload, headers={"Authorization": f"Bearer {settings.paystack_secret_key}"})
        response.raise_for_status()
        return response.json()["data"]


class ResendError(Exception):
    """A Resend API failure. `retryable` is True for 429, 5xx and network errors."""

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


async def send_resend_email(
    recipient: str,
    subject: str,
    html: str,
    *,
    text: str | None = None,
    from_email: str | None = None,
    reply_to: str | None = None,
    headers: dict[str, str] | None = None,
    tags: dict[str, str] | None = None,
    idempotency_key: str | None = None,
) -> tuple[str | None, str]:
    """Send one email through Resend. Returns (message_id, "sent").

    Returns (None, "skipped_not_configured") when no API key is set (development only; production
    config validation requires RESEND_API_KEY). Raises ResendError on failure, with
    `retryable=True` for rate limits (429), server errors (5xx) and network failures.
    """
    settings = get_settings()
    if not settings.resend_api_key:
        return None, "skipped_not_configured"
    payload: dict = {"from": from_email or settings.resend_from_email, "to": [recipient], "subject": subject, "html": html}
    if text:
        payload["text"] = text
    reply = reply_to if reply_to is not None else settings.resend_reply_to
    if reply:
        payload["reply_to"] = reply
    if headers:
        payload["headers"] = headers
    if tags:
        # Resend tag names/values allow only ASCII letters, numbers, underscores and dashes.
        clean = lambda value: re.sub(r"[^A-Za-z0-9_-]", "_", str(value))[:256]
        payload["tags"] = [{"name": clean(name), "value": clean(value)} for name, value in tags.items()]
    request_headers = {"Authorization": f"Bearer {settings.resend_api_key}", "Content-Type": "application/json"}
    if idempotency_key:
        request_headers["Idempotency-Key"] = idempotency_key[:256]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post("https://api.resend.com/emails", json=payload, headers=request_headers)
    except httpx.HTTPError as exc:
        raise ResendError(f"Resend request failed: {exc.__class__.__name__}", retryable=True) from exc
    if response.status_code >= 400:
        retryable = response.status_code == 429 or response.status_code >= 500
        detail = response.text[:500]
        raise ResendError(f"Resend returned {response.status_code}: {detail}", status_code=response.status_code, retryable=retryable)
    try:
        message_id = response.json().get("id")
    except ValueError:
        message_id = None
    return message_id, "sent"
