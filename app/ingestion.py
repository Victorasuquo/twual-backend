from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import SplitResult, urljoin, urlsplit, urlunsplit

import httpx

from .config import get_settings
from .mongo import store_source_snapshot


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.text: list[str] = []
        self.links: list[str] = []
        self.meta: dict[str, str] = {}
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag == "a" and values.get("href"):
            self.links.append(values["href"] or "")
        if tag == "meta" and values.get("content"):
            key = values.get("name") or values.get("property")
            if key:
                self.meta[key.lower()] = values["content"] or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self._in_title:
            self.title += f" {cleaned}"
        self.text.append(cleaned)


@dataclass
class ExtractedOpportunity:
    title: str
    summary: str
    category: str
    location: str
    application_url: str
    deadline: datetime | None
    benefits: list[str]
    eligibility: dict
    extraction: dict
    confidence: int


def content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


MAX_SOURCE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
ALLOWED_PORTS = {80, 443}
USER_AGENT = "TwualBot/1.0 (+https://twual.com/trust)"
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class SourceFetchError(ValueError):
    """Fetching a source failed. The message is safe to show to admins; details are logged."""


def is_public_address(value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    address = ipaddress.ip_address(value) if isinstance(value, str) else value
    if isinstance(address, ipaddress.IPv6Address):
        embedded = address.ipv4_mapped or address.sixtofour or (address.teredo[1] if address.teredo else None)
        if embedded is not None and not is_public_address(embedded):
            return False
    if address.is_private or address.is_loopback or address.is_link_local or address.is_multicast:
        return False
    if address.is_reserved or address.is_unspecified:
        return False
    if isinstance(address, ipaddress.IPv4Address) and address in _CGNAT:
        return False
    return address.is_global


def assert_safe_url(url: str) -> SplitResult:
    """Static checks: http(s), a hostname, ports 80/443 only, no credentials, no internal IP literal."""
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except ValueError as exc:
        raise SourceFetchError("Only public HTTP(S) source URLs are allowed") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SourceFetchError("Only public HTTP(S) source URLs are allowed")
    if parsed.username or parsed.password:
        raise SourceFetchError("Source URLs must not contain credentials")
    if port is not None and port not in ALLOWED_PORTS:
        raise SourceFetchError("Only ports 80 and 443 are allowed")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise SourceFetchError("Private source addresses are not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not is_public_address(literal):
        raise SourceFetchError("Private source addresses are not allowed")
    return parsed


async def resolve_host(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


async def _pinned_target(url: str) -> tuple[str, str, str]:
    """Validate a URL, resolve it, and return (request_url_with_ip, host_header, hostname).

    Every resolved address must be public, and the request is sent to the address we checked,
    so a DNS answer that changes between check and connect (rebinding) cannot reach inside.
    """
    parsed = assert_safe_url(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = await resolve_host(host, port)
    except (OSError, UnicodeError) as exc:
        raise SourceFetchError("Source host could not be resolved") from exc
    addresses = [item.split("%", 1)[0] for item in addresses]
    if not addresses or not all(is_public_address(item) for item in addresses):
        raise SourceFetchError("Private source addresses are not allowed")
    address = addresses[0]
    ip_host = f"[{address}]" if ":" in address else address
    netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    host_header = f"{host}:{parsed.port}" if parsed.port else host
    target = urlunsplit((parsed.scheme, netloc, parsed.path or "/", parsed.query, ""))
    return target, host_header, host


async def fetch_source(url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> tuple[bytes, str]:
    """SSRF-safe GET: public addresses only, manual redirects (each hop re-checked), 5 MB cap."""
    current = url
    async with httpx.AsyncClient(follow_redirects=False, timeout=15, transport=transport, headers={"User-Agent": USER_AGENT}) as client:
        for _ in range(MAX_REDIRECTS + 1):
            target, host_header, hostname = await _pinned_target(current)
            try:
                async with client.stream("GET", target, headers={"Host": host_header}, extensions={"sni_hostname": hostname}) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise SourceFetchError("Source returned an invalid redirect")
                        current = urljoin(current, location)
                        continue
                    if response.status_code >= 400:
                        raise SourceFetchError(f"Source responded with HTTP {response.status_code}")
                    declared = response.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > MAX_SOURCE_BYTES:
                        raise SourceFetchError("Source content is too large")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_SOURCE_BYTES:
                            raise SourceFetchError("Source content is too large")
                        chunks.append(chunk)
                    return b"".join(chunks), response.headers.get("content-type", "")
            except httpx.HTTPError as exc:
                raise SourceFetchError("Source could not be reached") from exc
    raise SourceFetchError("Source redirected too many times")


def safe_http_url(value: str | None) -> str | None:
    """Return an absolute http(s) URL, or None for javascript:, data:, relative or malformed values."""
    if not value:
        return None
    candidate = str(value).strip()
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    return candidate[:1000]


def _category(text: str) -> str:
    lowered = text.lower()
    for label, words in {
        "Study": ("scholarship", "study", "degree", "master"),
        "Fellowships": ("fellowship", "cohort"),
        "Work": ("job", "career", "internship", "employment"),
        "Capital": ("grant", "funding", "capital", "investment"),
        "Competitions": ("competition", "challenge", "prize"),
        "Learning": ("course", "training", "bootcamp", "learning"),
    }.items():
        if any(word in lowered for word in words):
            return label
    return "Platform"


def _deadline(text: str) -> datetime | None:
    match = re.search(r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b", text)
    if not match:
        return None
    try:
        return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)), tzinfo=timezone.utc)
    except ValueError:
        return None


def extract_opportunity(source_url: str, body: bytes, content_type: str) -> ExtractedOpportunity:
    parser = _PageParser()
    text_body = body.decode("utf-8", errors="ignore")
    if "html" in content_type or "<html" in text_body[:500].lower():
        parser.feed(text_body)
        readable = " ".join(parser.text)
        title = parser.title.strip() or parser.meta.get("og:title", "Opportunity from source")
        summary = parser.meta.get("description", " ".join(readable.split()[:60]))[:1000]
        absolute_links = [url for url in (safe_http_url(urljoin(source_url, link)) for link in parser.links) if url]
        application_url = next((link for link in absolute_links if any(token in link.lower() for token in ("apply", "application", "register"))), source_url)
    else:
        payload = json.loads(text_body)
        title = str(payload.get("title", "Opportunity from source"))
        summary = str(payload.get("summary", payload.get("description", "")))[:1000]
        application_url = safe_http_url(payload.get("application_url")) or source_url
        readable = json.dumps(payload)
    category = _category(f"{title} {summary} {readable}")
    deadline = _deadline(f"{summary} {readable}")
    application_url = safe_http_url(application_url) or safe_http_url(source_url) or ""
    confidence = 80 if title and summary and application_url else 35
    return ExtractedOpportunity(
        title=title[:240],
        summary=summary or "Opportunity details are available at the official source.",
        category=category,
        location="Nigeria" if "nigeria" in readable.lower() else "Africa",
        application_url=application_url,
        deadline=deadline,
        benefits=[],
        eligibility={},
        extraction={"provider": "rule_based_fallback", "content_type": content_type, "parsed_at": datetime.now(timezone.utc).isoformat()},
        confidence=confidence,
    )


async def persist_raw_snapshot(source_url: str, body: bytes, content_type: str) -> str:
    digest = content_hash(body)
    settings = get_settings()
    if not settings.mongodb_url:
        raise RuntimeError("MONGODB_URL is required for opportunity ingestion")
    return await store_source_snapshot(source_url, body, content_type, digest)
