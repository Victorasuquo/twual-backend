from datetime import UTC

import pytest

from app.ingestion import assert_safe_url, extract_opportunity


def test_extract_opportunity_normalises_html() -> None:
    html = b"<html><head><title>Build Fellowship</title><meta name='description' content='A research fellowship for Nigerian students.'></head><body>Deadline 2026-10-30 <a href='/apply'>Apply now</a></body></html>"
    item = extract_opportunity("https://official.example/opportunity", html, "text/html")
    assert item.title == "Build Fellowship"
    assert item.category == "Fellowships"
    assert item.application_url == "https://official.example/apply"
    assert item.deadline is not None and item.deadline.tzinfo == UTC
    assert item.confidence >= 80


def test_private_source_urls_are_rejected() -> None:
    with pytest.raises(ValueError):
        assert_safe_url("http://127.0.0.1:8000/private")
