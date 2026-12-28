"""Taxonomy normalisation, fit weights and gates, CV upload validation, parsing and applying suggestions."""

import io
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from helpers_runner import register, relaxed_rate_limits

from app import cv_parse, taxonomy
from app.main import app
from app.models import Opportunity, RunnerProfile
from app.services import calculate_fit, fit_details

__all__ = ["relaxed_rate_limits"]  # autouse fixture

CV_TEXT = (
    "Ada Runner - Lagos. B.Sc. Computer Science, University of Lagos, 2016 - 2020. "
    "Software Engineer at Paystack 2020 - Present. Skills: Python, SQL, React, Docker, Data Science, "
    "Machine Learning, Public Speaking. Languages: English, Yoruba, French."
)


def minimal_pdf(text: str) -> bytes:
    """A valid one-page PDF with a Helvetica text line, built by hand (no PDF writer needed)."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 9 Tf 20 800 Td ({safe}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 2400 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return out.getvalue()


def minimal_docx(text: str) -> bytes:
    docx = pytest.importorskip("docx")
    document = docx.Document()
    for line in text.split(". "):
        document.add_paragraph(line)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _opportunity(**values) -> Opportunity:
    defaults = {"title": "Opportunity", "summary": "Summary text.", "category": "Job", "location": "Nigeria", "application_url": "https://example.com", "source_url": "https://example.com", "deadline": datetime.now(timezone.utc) + timedelta(days=5), "eligibility": {}, "fit_metadata": {}}
    return Opportunity(**{**defaults, **values})


def test_category_normalisation_covers_existing_data() -> None:
    for raw, slug in {"Jobs": "job", "Internship": "internship", "travel grant": "grant", "Graduate Programme": "graduate-programme", "Study": "scholarship", "Volunteer": "volunteering", "Bootcamp": "training", "Speaker call": "conference"}.items():
        assert taxonomy.normalise_category(raw) == slug, raw
    assert taxonomy.normalise_category("Nonsense") is None
    assert "jobs" in taxonomy.category_names("job")
    assert taxonomy.normalise_career_stage("Student") == "undergraduate"
    assert taxonomy.normalise_interest("Data Science") == "data-science"


def test_fit_weights_and_nationality_gate() -> None:
    profile = RunnerProfile(nationality="Nigerian", location="Lagos", career_stage="early-career", interests=["job", "software-engineering"], skills=["Python"], constraints={})
    strong = _opportunity(title="Python software engineering job", category="Jobs", location="Lagos, Nigeria", eligibility={"experience_level": "Entry level"})
    result = fit_details(profile, strong)
    assert result.score == 35 + 24 + 20 + 15  # category, two term hits, location, stage
    assert "Job interest" in result.matched_factors and "Python" in result.matched_factors
    gated = _opportunity(title="Python job", category="Job", eligibility={"nationalities": ["Ghana", "Kenya"]})
    gate = fit_details(profile, gated)
    assert gate.score == 0 and "Ghana" in gate.reason and gate.missing_requirements == ["nationality"]
    assert calculate_fit(profile, _opportunity(eligibility={"countries": "Nigeria, Ghana"})) > 0
    assert calculate_fit(profile, _opportunity(eligibility={"nationality": ["African countries"]})) > 0
    assert calculate_fit(profile, _opportunity(eligibility={"nigeria_eligible": False})) == 0
    assert calculate_fit(None, strong) == 0


def test_cv_analysis_detects_facts() -> None:
    facts = cv_parse.analyse(CV_TEXT)
    assert {"Python", "SQL", "React", "Docker", "Public Speaking"} <= set(facts["skills"])
    assert {"data-science", "software-engineering", "artificial-intelligence"} & set(facts["interests"])
    assert facts["education_level"] == "bachelors" and "tech" in facts["fields"]
    assert set(facts["languages"]) == {"English", "French", "Yoruba"}
    assert facts["years_experience"] and facts["years_experience"] >= 6
    assert facts["career_stage"] in {"early-career", "mid-career"}
    assert cv_parse.analyse("I go to the market")["skills"] == []  # 'Go' only counts as written


def test_upload_rejects_non_pdf_docx_and_sanitises_filenames() -> None:
    with TestClient(app) as client:
        headers, _ = register(client)
        fake = client.post("/api/v1/me/resume", headers=headers, files={"file": ("cv.pdf", b"just text pretending", "application/pdf")})
        assert fake.status_code == 415
        exe = client.post("/api/v1/me/resume", headers=headers, files={"file": ("cv.docx", b"MZ\x90\x00binary", "application/octet-stream")})
        assert exe.status_code == 415
        big = client.post("/api/v1/me/resume", headers=headers, files={"file": ("cv.pdf", b"%PDF-" + b"0" * (5 * 1024 * 1024 + 10), "application/pdf")})
        assert big.status_code == 413
        spaced = client.post("/api/v1/me/resume", headers=headers, files={"file": ("My CV (final) ../2024 é.pdf", minimal_pdf(CV_TEXT), "application/octet-stream")})
        assert spaced.status_code == 201, spaced.text
        assert spaced.json()["filename"] == "2024 .pdf"
        other, _ = register(client)
        assert client.post(f"/api/v1/me/resume/{spaced.json()['id']}/parse", headers=other).status_code == 404


def test_pdf_parse_suggests_and_apply_merges_confirmed_values() -> None:
    pytest.importorskip("pypdf")
    with TestClient(app) as client:
        headers, _ = register(client)
        client.patch("/api/v1/me", headers=headers, json={"skills": ["Python"], "interests": ["Job"]})
        uploaded = client.post("/api/v1/me/resume", headers=headers, files={"file": ("ada cv.pdf", minimal_pdf(CV_TEXT), "application/pdf")}).json()
        assert client.post(f"/api/v1/me/resume/{uploaded['id']}/apply", headers=headers, json={"skills": ["SQL"]}).status_code == 409
        parsed = client.post(f"/api/v1/me/resume/{uploaded['id']}/parse", headers=headers)
        assert parsed.status_code == 200, parsed.text
        body = parsed.json()
        assert body["parse_status"] == "needs_review" and "SQL" in body["extracted_facts"]["skills"]
        assert "Python" not in body["suggestions"]["skills"] and "SQL" in body["suggestions"]["skills"]
        profile = client.get("/api/v1/me", headers=headers).json()["profile"]
        assert profile["skills"] == ["Python"]  # nothing applied silently
        applied = client.post(f"/api/v1/me/resume/{uploaded['id']}/apply", headers=headers, json={"skills": ["SQL", "Docker"], "interests": ["data-science"], "career_stage": "early-career"}).json()["profile"]
        assert applied["skills"] == ["Python", "SQL", "Docker"] and applied["interests"] == ["job", "data-science"]
        assert applied["career_stage"] == "early-career"
        assert client.post(f"/api/v1/me/resume/{uploaded['id']}/apply", headers=headers, json={"interests": ["not a real tag"]}).status_code == 422


def test_docx_parse() -> None:
    content = minimal_docx(CV_TEXT)
    assert cv_parse.detect_kind(content) == "docx"
    with TestClient(app) as client:
        headers, _ = register(client)
        uploaded = client.post("/api/v1/me/resume", headers=headers, files={"file": ("cv.docx", content, cv_parse.DOCX_MIME)}).json()
        parsed = client.post(f"/api/v1/me/resume/{uploaded['id']}/parse", headers=headers).json()
        assert parsed["extracted_facts"]["education_level"] == "bachelors" and "React" in parsed["extracted_facts"]["skills"]


def test_corrupt_pdf_is_a_clean_error() -> None:
    pytest.importorskip("pypdf")
    with TestClient(app) as client:
        headers, _ = register(client)
        uploaded = client.post("/api/v1/me/resume", headers=headers, files={"file": ("broken.pdf", b"%PDF-1.4\n garbage without objects", "application/pdf")}).json()
        response = client.post(f"/api/v1/me/resume/{uploaded['id']}/parse", headers=headers)
        assert response.status_code in {200, 422}
        if response.status_code == 422:
            assert client.get("/api/v1/me/resumes", headers=headers).json()[0]["parse_status"] == "failed"
