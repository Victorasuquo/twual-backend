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
    """Start a Twual Pro checkout. Prefer billing_checkout in routers/billing.py, which also
    records the BillingCheckoutSession that the webhook needs to grant Pro."""
    settings = get_settings()
    return await PaystackProvider().initialize_transaction(
        email=email,
        amount=settings.paystack_pro_amount,
        currency=settings.paystack_currency,
        plan_code=plan_code or settings.paystack_pro_plan_code or settings.paystack_plus_plan_code or None,
        metadata={"user_id": user_id, "product": "twual_pro"},
        callback_url=settings.paystack_callback_url or f"{settings.frontend_url.rstrip('/')}/app/billing/result",
    )


class ProviderError(RuntimeError):
    """A payment-provider failure. ``retryable`` is True for network errors, timeouts, 429 and
    5xx: the provider may be down, so checkout fails over to the next one."""

    def __init__(self, message: str, *, provider: str, status_code: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable


async def _provider_request(provider: str, client: httpx.AsyncClient | None, timeout: float, method: str, url: str, secret: str, **kwargs) -> dict:
    """One authenticated JSON request. Errors become ProviderError; secrets never reach messages."""
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        response = await http.request(method, url, headers={"Authorization": f"Bearer {secret}"}, **kwargs)
    except httpx.TimeoutException as exc:
        raise ProviderError(f"{provider} timed out", provider=provider, retryable=True) from exc
    except httpx.HTTPError as exc:
        raise ProviderError(f"{provider} is unreachable: {type(exc).__name__}", provider=provider, retryable=True) from exc
    finally:
        if owns_client:
            await http.aclose()
    if response.status_code >= 400:
        message = ""
        try:
            message = str(response.json().get("message") or "")
        except ValueError:
            pass
        retryable = response.status_code == 429 or response.status_code >= 500
        raise ProviderError(f"{provider} returned HTTP {response.status_code}" + (f": {message[:200]}" if message else ""), provider=provider, status_code=response.status_code, retryable=retryable)
    try:
        body = response.json()
    except ValueError as exc:
        raise ProviderError(f"{provider} returned a non-JSON response", provider=provider, status_code=response.status_code, retryable=True) from exc
    if not isinstance(body, dict):
        raise ProviderError(f"{provider} returned an unexpected response", provider=provider, status_code=response.status_code)
    return body


class PaystackProvider:
    """Small provider boundary so billing logic never depends on HTTP details."""

    name = "paystack"

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        settings = get_settings()
        if not settings.paystack_secret_key:
            raise ProviderError("PAYSTACK_SECRET_KEY is not configured", provider=self.name)
        body = await _provider_request(
            self.name, self._client, settings.paystack_request_timeout_seconds,
            method, f"https://api.paystack.co{path}", settings.paystack_secret_key, **kwargs,
        )
        if not body.get("status", True):
            raise ProviderError(str(body.get("message") or "Paystack request failed"), provider=self.name)
        return body.get("data", body)

    async def initialize_transaction(self, *, email: str, amount: int, currency: str, plan_code: str | None, metadata: dict, callback_url: str, reference: str | None = None, customer_name: str | None = None) -> dict:
        # custom_fields show on the Paystack receipt and dashboard next to the payment.
        paystack_metadata = {**metadata, "custom_fields": [
            {"display_name": "Product", "variable_name": "product", "value": "Twual Pro"},
            {"display_name": "Billed by", "variable_name": "billed_by", "value": f"{billing_company()}, the company behind Twual"},
        ]}
        payload = {"email": email, "amount": amount, "currency": currency, "metadata": paystack_metadata, "callback_url": callback_url}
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

    async def fetch_plan(self, plan_code: str) -> dict:
        return await self._request("GET", f"/plan/{plan_code}")

    async def fetch_webhook_event(self, reference: str) -> dict:
        return await self.verify_transaction(reference)


def billing_company() -> str:
    return get_settings().billing_company_name.strip() or "Twual"


def billing_logo() -> str:
    settings = get_settings()
    return settings.billing_logo_url or f"{settings.frontend_url.rstrip('/')}/icons/icon-512.png"


def flutterwave_amount(amount_minor: int) -> int | float:
    """Flutterwave takes major units: 99900 kobo -> 999, 99 cents -> 0.99."""
    if amount_minor % 100 == 0:
        return amount_minor // 100
    return round(amount_minor / 100, 2)


def verify_flutterwave_hash(signature: str | None) -> bool:
    """Flutterwave echoes the dashboard "secret hash" in the verif-hash header (not an HMAC), so
    a valid header only admits the event; every charge is re-verified with the API before value."""
    secret = get_settings().flutterwave_secret_hash
    if not secret or not signature:
        return False
    return hmac.compare_digest(secret.encode(), signature.encode())


class FlutterwaveProvider:
    """Flutterwave v3: hosted checkout, transaction verification and subscriptions."""

    name = "flutterwave"
    base_url = "https://api.flutterwave.com/v3"

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        settings = get_settings()
        if not settings.flutterwave_secret_key:
            raise ProviderError("FLUTTERWAVE_SECRET_KEY is not configured", provider=self.name)
        body = await _provider_request(
            self.name, self._client, settings.flutterwave_request_timeout_seconds,
            method, f"{self.base_url}{path}", settings.flutterwave_secret_key, **kwargs,
        )
        if str(body.get("status") or "").lower() != "success":
            raise ProviderError(str(body.get("message") or "Flutterwave request failed")[:200], provider=self.name)
        return body

    async def initialize_transaction(self, *, email: str, amount: int, currency: str, plan_code: str | None, metadata: dict, callback_url: str, reference: str, customer_name: str | None = None) -> dict:
        """Create a hosted payment link. ``amount`` is in minor units, like Paystack's."""
        payload: dict = {
            "tx_ref": reference,
            "amount": flutterwave_amount(amount),
            "currency": currency,
            "redirect_url": callback_url,
            "customer": {"email": email, **({"name": customer_name} if customer_name else {})},
            "customizations": {"title": "Twual Pro", "description": f"Twual Pro, billed by {billing_company()}", "logo": billing_logo()},
            "meta": {key: str(value) for key, value in metadata.items()},
            "session_duration": 120,  # minutes; matches the checkout session lifetime
        }
        if plan_code:
            payload["payment_plan"] = int(plan_code) if str(plan_code).isdigit() else plan_code
        else:
            payload["payment_options"] = "card,banktransfer,ussd"
        body = await self._request("POST", "/payments", json=payload)
        link = (body.get("data") or {}).get("link")
        return {"authorization_url": link, "reference": reference, "provider": self.name}

    async def verify_transaction(self, transaction_id: str | int) -> dict:
        return (await self._request("GET", f"/transactions/{int(transaction_id)}/verify")).get("data") or {}

    async def verify_by_reference(self, reference: str) -> dict:
        return (await self._request("GET", "/transactions/verify_by_reference", params={"tx_ref": reference})).get("data") or {}

    async def fetch_plan(self, plan_id: str) -> dict:
        return (await self._request("GET", f"/payment-plans/{int(plan_id)}")).get("data") or {}

    async def list_subscriptions(self, **filters) -> list[dict]:
        params = {key: value for key, value in filters.items() if value not in (None, "")}
        data = (await self._request("GET", "/subscriptions", params=params)).get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def cancel_subscription(self, subscription_id: str, email_token: str | None = None) -> dict:
        return (await self._request("PUT", f"/subscriptions/{int(subscription_id)}/cancel")).get("data") or {}

    async def enable_subscription(self, subscription_id: str, email_token: str | None = None) -> dict:
        return (await self._request("PUT", f"/subscriptions/{int(subscription_id)}/activate")).get("data") or {}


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
