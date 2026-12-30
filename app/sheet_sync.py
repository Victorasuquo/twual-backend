"""Public Google Sheet synchronisation for the admin review workflow.

The sheet is an editorial intake surface. It is never treated as permission to
publish: clean rows become pending Trustcore candidates and still need a human
decision before entering The Line.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import httpx

from .config import Settings

SHEET_HEADERS = {
    "record_id": "Opportunity ID",
    "title": "Title",
    "provider": "Provider / Organization",
    "category": "Category",
    "subcategory": "Subcategory",
    "country_region": "Country / Region",
    "format_location": "Format / Location",
    "target_audience": "Target Audience",
    "nigeria_eligible": "Nigeria Eligible?",
    "africa_eligible": "Africa Eligible?",
    "eligibility_summary": "Eligibility Summary",
    "qualification_status": "Qualification Status",
    "funding_benefit": "Funding / Benefit",
    "deadline": "Application Deadline",
    "deadline_status": "Deadline Status",
    "application_url": "Application URL",
    "source_url": "Source URL",
    "image_url": "Image URL",
    "tags": "Tags",
    "short_description": "Short Description",
    "application_status": "Application Status",
    "priority_fit": "Priority / Fit",
    "source_confidence": "Source Confidence",
    "verified_at": "Verified At (WAT)",
    "first_seen": "First Seen (WAT)",
    "last_seen": "Last Seen (WAT)",
    "canonical_url": "Canonical URL",
    "dedupe_key": "Dedupe Key",
    "language": "Language",
    "cost_to_apply": "Cost to Apply",
    "age_range": "Age Range",
    "education_level": "Education Level",
    "experience_level": "Experience Level",
    "sector_theme": "Sector / Theme",
    "remote": "Remote?",
    "notes": "Notes",
}

ALLOWED_CATEGORIES = {
    "grant", "scholarship", "fellowship", "accelerator", "incubator", "internship",
    "job", "competition", "hackathon", "conference", "travel grant", "research",
    "residency", "exchange", "training", "bootcamp", "award", "funding",
    "speaker call", "volunteer", "other",
}
WAT = ZoneInfo("Africa/Lagos")


@dataclass
class ParsedSheetRow:
    row_number: int
    raw: dict[str, str]
    normalized: dict[str, Any]
    errors: list[str]
    warnings: list[str]
    content_hash: str
    dedupe_key: str


def public_csv_url(settings: Settings) -> str:
    return (
        f"https://docs.google.com/spreadsheets/d/{settings.google_sheets_spreadsheet_id}"
        # headers=1: without it Google guesses the header row count and, on a sheet with mixed
        # column types, glues many data rows into the header ("Opportunity ID TWUAL-2026-0001 ..."),
        # which made every sync fail with "missing columns".
        f"/gviz/tq?tqx=out:csv&headers=1&sheet={quote(settings.google_sheets_opportunities_tab)}"
    )


async def fetch_public_csv(settings: Settings) -> bytes:
    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=settings.google_sheets_request_timeout_seconds,
        headers={"User-Agent": "TwualSheetSync/1.0 (+https://twual.com/trust)"},
    ) as client:
        response = await client.get(public_csv_url(settings))
        response.raise_for_status()
        # Google sometimes returns a CSV download with a generic content type.
        if (
            "text/csv" not in response.headers.get("content-type", "")
            and not response.content.startswith(b"\xef\xbb\xbf\"")
            and b"Opportunity ID" not in response.content[:5000]
        ):
            raise RuntimeError("The public Google Sheet did not return an Opportunities CSV")
        return response.content


def _clean(value: Any) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip()


def _bool(value: str) -> bool | None:
    lowered = _clean(value).lower()
    if lowered in {"yes", "true", "y", "1"}:
        return True
    if lowered in {"no", "false", "n", "0"}:
        return False
    return None


def _split_tags(value: str) -> list[str]:
    return [_clean(item) for item in _clean(value).split(",") if _clean(item)]


def _url(value: str) -> str | None:
    parsed = urlparse(_clean(value))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return _clean(value)


def _deadline(value: str) -> datetime | None:
    cleaned = _clean(value)
    if not cleaned:
        return None
    try:
        parsed = date.fromisoformat(cleaned[:10])
    except ValueError:
        try:
            parsed = datetime.fromisoformat(cleaned).date()
        except ValueError:
            return None
    # A date-only deadline means the opportunity closes at the end of that day
    # in the sheet's declared Africa/Lagos timezone.
    return datetime.combine(parsed, time.max, tzinfo=WAT).astimezone(timezone.utc)


def _initials(provider: str) -> str:
    words = [word for word in _clean(provider).replace("/", " ").split() if word]
    return "".join(word[0] for word in words[:2]).upper() or "TW"


def parse_csv(content: bytes) -> list[ParsedSheetRow]:
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    headers = set(reader.fieldnames or [])
    required_headers = {SHEET_HEADERS[key] for key in ("title", "provider", "category", "eligibility_summary", "deadline", "application_url", "source_url", "short_description")}
    missing_headers = required_headers - headers
    if missing_headers:
        raise ValueError(f"The Opportunities tab is missing columns: {', '.join(sorted(missing_headers))}")

    rows: list[ParsedSheetRow] = []
    for row_number, raw_row in enumerate(reader, start=2):
        raw = {key: _clean(value) for key, value in raw_row.items() if key}
        if not any(raw.values()):
            continue
        value = {key: raw.get(header, "") for key, header in SHEET_HEADERS.items()}
        errors: list[str] = []
        warnings: list[str] = []
        title = value["title"]
        provider = value["provider"]
        category = value["category"]
        description = value["short_description"] or value["eligibility_summary"]
        application_url = _url(value["application_url"])
        source_url = _url(value["source_url"])
        canonical_url = _url(value["canonical_url"]) or source_url
        deadline = _deadline(value["deadline"])
        deadline_status = value["deadline_status"].lower()
        nigeria_eligible = _bool(value["nigeria_eligible"])
        africa_eligible = _bool(value["africa_eligible"])

        for label, field in (("title", title), ("provider", provider), ("category", category), ("eligibility summary", value["eligibility_summary"]), ("short description", description)):
            if not field:
                errors.append(f"Missing {label}")
        if not application_url:
            errors.append("Application URL must be a valid public http(s) URL")
        if not source_url:
            errors.append("Source URL must be a valid public http(s) URL")
        if not deadline:
            errors.append("Missing or invalid application deadline")
        elif deadline <= datetime.now(timezone.utc):
            errors.append("Application deadline has passed")
        if deadline_status == "closed":
            errors.append("Sheet marks this opportunity as closed")
        if category.lower() not in ALLOWED_CATEGORIES:
            warnings.append(f"Category '{category}' is not in the Twual taxonomy")
        if nigeria_eligible is not True and africa_eligible is not True:
            warnings.append("Nigeria/Africa eligibility is not explicitly confirmed")
        if value["source_confidence"].lower() != "high":
            warnings.append("Source confidence is not marked High; reviewer must verify the primary page")
        image_url = _url(value["image_url"])
        if value["image_url"] and not image_url:
            warnings.append("Image URL is not a valid public http(s) URL")

        dedupe_key = value["dedupe_key"] or "|".join(part for part in (provider.lower(), title.lower(), value["deadline"][:4]) if part)
        normalized = {
            "record_id": value["record_id"],
            "title": title,
            "provider": provider,
            "subcategory": value["subcategory"],
            "category": category,
            "country_region": value["country_region"],
            "format_location": value["format_location"],
            "target_audience": value["target_audience"],
            "nigeria_eligible": nigeria_eligible,
            "africa_eligible": africa_eligible,
            "eligibility_summary": value["eligibility_summary"],
            "qualification_status": value["qualification_status"],
            "funding_benefit": value["funding_benefit"],
            "deadline": deadline.isoformat() if deadline else None,
            "deadline_status": value["deadline_status"],
            "application_url": application_url,
            "source_url": source_url,
            "canonical_url": canonical_url,
            "image_url": image_url,
            "tags": _split_tags(value["tags"]),
            "short_description": description,
            "priority_fit": value["priority_fit"],
            "source_confidence": value["source_confidence"],
            "language": value["language"],
            "cost_to_apply": value["cost_to_apply"],
            "age_range": value["age_range"],
            "education_level": value["education_level"],
            "experience_level": value["experience_level"],
            "sector_theme": value["sector_theme"],
            "remote": _bool(value["remote"]),
            "notes": value["notes"],
            "dedupe_key": dedupe_key,
        }
        digest = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        rows.append(ParsedSheetRow(row_number, raw, normalized, errors, warnings, digest, dedupe_key))
    return rows


def candidate_fields(row: ParsedSheetRow, raw_snapshot_ref: str | None) -> dict[str, Any]:
    data = row.normalized
    metadata = {
        "origin": "google_sheet",
        "sheet_record_id": data.get("record_id"),
        "sheet_row_number": row.row_number,
        "sheet_dedupe_key": row.dedupe_key,
        "sheet_content_hash": row.content_hash,
        "source_name": data["provider"],
        "source": {"name": data["provider"], "tier": "Pending Trustcore", "initials": _initials(data["provider"])},
        "subcategory": data.get("subcategory"),
        "value": {"label": data.get("funding_benefit") or "See official source"},
        "where": {"label": data.get("format_location") or data.get("country_region") or "See official source", "mode": "Remote" if data.get("remote") is True else "In person"},
        "level": data.get("education_level") or data.get("experience_level"),
        "tags": data.get("tags", []),
        "image_url": data.get("image_url"),
        "media": ([{"type": "image", "url": data["image_url"], "alt_text": f"{data['title']} by {data['provider']}"}] if data.get("image_url") else []),
        "required_documents": [],
        "application_steps": ["Review the official source", "Prepare the required documents", "Apply before the deadline"],
        "raw_sheet": row.raw,
        "validation_warnings": row.warnings,
        "raw_snapshot_ref": raw_snapshot_ref,
    }
    eligibility = {
        "summary": data.get("eligibility_summary"),
        "target_audience": data.get("target_audience"),
        "nigeria_eligible": data.get("nigeria_eligible"),
        "africa_eligible": data.get("africa_eligible"),
        "qualification_status": data.get("qualification_status"),
        "age_range": data.get("age_range"),
        "education_level": data.get("education_level"),
        "experience_level": data.get("experience_level"),
        "cost_to_apply": data.get("cost_to_apply"),
        "language": data.get("language"),
    }
    return {
        "title": data["title"],
        "summary": data["short_description"],
        "category": data["category"],
        "location": data.get("country_region") or data.get("format_location") or "Nigeria",
        "application_url": data["application_url"],
        "source_url": data["source_url"],
        "deadline": datetime.fromisoformat(data["deadline"]) if data.get("deadline") else None,
        "benefits": [data["funding_benefit"]] if data.get("funding_benefit") else [],
        "eligibility": eligibility,
        "extraction": metadata,
        "confidence": 90 if data.get("source_confidence", "").lower() == "high" else 65,
    }
