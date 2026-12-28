from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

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


def assert_safe_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only public HTTP(S) source URLs are allowed")
    try:
        address = ipaddress.ip_address(parsed.hostname)
        if address.is_private or address.is_loopback or address.is_link_local:
            raise ValueError("Private source addresses are not allowed")
    except ValueError as exc:
        if str(exc) == "Private source addresses are not allowed":
            raise


async def fetch_source(url: str) -> tuple[bytes, str]:
    assert_safe_url(url)
    async with httpx.AsyncClient(follow_redirects=True, timeout=15, headers={"User-Agent": "TwualBot/0.1 (+https://twual.app/trust)"}) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.content[:2_000_000], response.headers.get("content-type", "")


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
        absolute_links = [urljoin(source_url, link) for link in parser.links]
        application_url = next((link for link in absolute_links if any(token in link.lower() for token in ("apply", "application", "register"))), source_url)
    else:
        payload = json.loads(text_body)
        title = str(payload.get("title", "Opportunity from source"))
        summary = str(payload.get("summary", payload.get("description", "")))[:1000]
        application_url = str(payload.get("application_url", source_url))
        readable = json.dumps(payload)
    category = _category(f"{title} {summary} {readable}")
    deadline = _deadline(f"{summary} {readable}")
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
