"""CV text extraction and fact suggestions.

Only PDF and DOCX are accepted (checked by magic bytes, not the client's content type). Extraction
is capped (50 pages, 200k characters, bounded decompressed size) and runs off the event loop with a
timeout. The output is a set of *suggestions*; nothing is applied to the profile until the Runner
confirms it through POST /me/resume/{id}/apply.
"""

from __future__ import annotations

import asyncio
import io
import re
import zipfile
from datetime import datetime, timezone

from . import taxonomy

try:  # Optional at import time so the API still boots if the parser libraries are missing.
    from pypdf import PdfReader
except ImportError:  # pragma: no cover - exercised only in minimal environments
    PdfReader = None
try:
    import docx as python_docx
except ImportError:  # pragma: no cover
    python_docx = None

MAX_PAGES = 50
MAX_CHARS = 200_000
MAX_DOCX_UNCOMPRESSED = 40 * 1024 * 1024
PARSE_TIMEOUT_SECONDS = 20

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class CVParseError(Exception):
    """The file could not be read as a CV (corrupt, encrypted, unsupported or too complex)."""


class ParserUnavailable(CVParseError):
    """The PDF/DOCX library is not installed on this server."""


def detect_kind(content: bytes) -> str | None:
    if content.startswith(b"%PDF-"):
        return "pdf"
    if content.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                if "word/document.xml" in archive.namelist():
                    return "docx"
        except zipfile.BadZipFile:
            return None
    return None


def _pdf_text(content: bytes) -> str:
    if PdfReader is None:
        raise ParserUnavailable("PDF parsing is not available on this server")
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            raise CVParseError("This PDF is password protected")
        parts: list[str] = []
        total = 0
        for page in reader.pages[:MAX_PAGES]:
            text = page.extract_text() or ""
            parts.append(text)
            total += len(text)
            if total >= MAX_CHARS:
                break
    except CVParseError:
        raise
    except Exception as exc:  # pypdf raises many types for malformed files
        raise CVParseError("This PDF could not be read") from exc
    return "\n".join(parts)[:MAX_CHARS]


def _docx_text(content: bytes) -> str:
    if python_docx is None:
        raise ParserUnavailable("DOCX parsing is not available on this server")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(info.file_size for info in archive.infolist()) > MAX_DOCX_UNCOMPRESSED:
                raise CVParseError("This document is too large to read")
        document = python_docx.Document(io.BytesIO(content))
        parts: list[str] = []
        total = 0
        for paragraph in document.paragraphs:
            parts.append(paragraph.text)
            total += len(paragraph.text)
            if total >= MAX_CHARS:
                break
        for table in document.tables:
            if total >= MAX_CHARS:
                break
            for row in table.rows:
                text = " ".join(cell.text for cell in row.cells)
                parts.append(text)
                total += len(text)
    except CVParseError:
        raise
    except Exception as exc:
        raise CVParseError("This document could not be read") from exc
    return "\n".join(parts)[:MAX_CHARS]


def extract_text_sync(content: bytes) -> str:
    kind = detect_kind(content)
    if kind == "pdf":
        return _pdf_text(content)
    if kind == "docx":
        return _docx_text(content)
    raise CVParseError("Upload a PDF or DOCX CV")


async def extract_text(content: bytes) -> str:
    try:
        return await asyncio.wait_for(asyncio.to_thread(extract_text_sync, content), timeout=PARSE_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise CVParseError("This CV took too long to read") from exc


COMMON_SKILLS = [
    # Software and data
    "Python", "JavaScript", "TypeScript", "Java", "C++", "C#", "Go", "Rust", "PHP", "Ruby", "Kotlin", "Swift",
    "Dart", "Flutter", "React", "React Native", "Angular", "Vue", "Next.js", "Node.js", "Django", "Flask",
    "FastAPI", "Laravel", "Spring", "HTML", "CSS", "Tailwind", "SQL", "PostgreSQL", "MySQL", "MongoDB",
    "Redis", "Firebase", "GraphQL", "REST APIs", "Git", "Docker", "Kubernetes", "AWS", "Azure",
    "Google Cloud", "Linux", "DevOps", "CI/CD", "Terraform", "Machine Learning", "Deep Learning", "NLP",
    "Computer Vision", "TensorFlow", "PyTorch", "Pandas", "NumPy", "R", "Excel", "Power BI", "Tableau",
    "Data Analysis", "Data Visualization", "Statistics", "SPSS", "Stata", "MATLAB", "Blockchain",
    "Penetration Testing", "Network Security", "Networking", "QA Testing", "Agile", "Scrum", "Jira",
    # Design and media
    "Figma", "Adobe Photoshop", "Adobe Illustrator", "Adobe Premiere", "After Effects", "Canva",
    "UI Design", "UX Research", "Graphic Design", "Video Editing", "Copywriting", "Content Writing",
    "Content Creation", "Social Media Management", "SEO", "Digital Marketing", "Email Marketing",
    "Brand Strategy", "Public Relations", "Photography", "Storytelling", "Blogging", "Podcasting",
    # Business and finance
    "Project Management", "Product Management", "Business Development", "Business Analysis",
    "Financial Analysis", "Financial Modelling", "Bookkeeping", "QuickBooks", "Auditing", "Taxation",
    "Budgeting", "Fundraising", "Grant Writing", "Customer Service", "Sales", "Negotiation",
    "Procurement", "Logistics", "Inventory Management", "Human Resources", "Recruitment",
    "Market Research", "Strategy", "Risk Management", "Compliance",
    # Research, health, science
    "Research", "Academic Writing", "Literature Review", "Data Collection", "Survey Design",
    "Monitoring and Evaluation", "Laboratory", "Clinical Research", "Epidemiology", "Biostatistics",
    "Patient Care", "First Aid", "GIS", "AutoCAD", "SolidWorks", "Embedded Systems", "Arduino",
    "Electrical Installation", "Solar Installation", "Surveying",
    # People and leadership
    "Leadership", "Team Management", "Mentoring", "Public Speaking", "Communication", "Teamwork",
    "Problem Solving", "Critical Thinking", "Event Planning", "Community Management", "Advocacy",
    "Policy Analysis", "Teaching", "Tutoring", "Curriculum Development", "Facilitation",
    "Volunteer Management", "Translation", "Writing", "Editing",
]

LANGUAGES = [
    "English", "French", "Yoruba", "Igbo", "Hausa", "Nigerian Pidgin", "Pidgin", "Efik", "Ibibio",
    "Arabic", "Portuguese", "Spanish", "German", "Swahili", "Chinese", "Mandarin", "Twi", "Fulfulde",
    "Tiv", "Urhobo", "Edo", "Ijaw", "Kanuri", "Italian", "Russian", "Amharic", "Zulu", "Wolof",
]

EDUCATION_PATTERNS: list[tuple[str, str]] = [
    ("phd", r"\b(ph\.?\s?d|doctorate|doctor of philosophy|d\.phil)\b"),
    ("masters", r"\b(m\.?\s?sc|m\.?\s?a\b|mba|m\.?\s?eng|master'?s|masters|master of|m\.?\s?phil|llm)\b"),
    ("bachelors", r"\b(b\.?\s?sc|b\.?\s?a\b|b\.?\s?eng|b\.?\s?tech|bachelor'?s|bachelor of|llb|mbbs|b\.?\s?ed|b\.?\s?pharm)\b"),
    ("diploma", r"\b(hnd|ond|national diploma|higher national diploma|diploma)\b"),
    ("secondary", r"\b(ssce|waec|neco|senior secondary|high school|secondary school)\b"),
]

FIELD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "tech": ("computer science", "software", "information technology", "computer engineering", "data science"),
    "business": ("business administration", "management", "marketing", "entrepreneurship"),
    "finance": ("accounting", "finance", "banking", "economics", "actuarial"),
    "health": ("medicine", "nursing", "pharmacy", "public health", "medical", "anatomy", "physiology"),
    "law": ("law", "llb", "legal"),
    "arts-media": ("mass communication", "journalism", "theatre", "fine art", "english literature", "film"),
    "agriculture": ("agriculture", "agronomy", "animal science", "fisheries", "agricultural"),
    "energy": ("petroleum", "energy", "renewable", "oil and gas"),
    "education": ("education", "teaching", "pedagogy"),
    "public-policy": ("political science", "public administration", "international relations", "policy"),
    "engineering": ("engineering", "mechanical", "civil", "electrical", "chemical engineering"),
    "science": ("biology", "chemistry", "physics", "mathematics", "microbiology", "biochemistry", "geology"),
    "climate": ("environmental", "climate", "sustainability", "conservation"),
}

YEAR_RANGE = re.compile(r"\b((?:19|20)\d{2})\s*(?:-|–|—|to)\s*((?:19|20)\d{2}|present|current|date|now)\b", re.IGNORECASE)
EXPLICIT_YEARS = re.compile(r"\b(\d{1,2})\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:professional\s+|work\s+|industry\s+)?experience\b", re.IGNORECASE)


def _find(text: str, term: str) -> bool:
    # Short terms (R, Go, SQL, Edo) only count when written the same way, to avoid matching prose.
    flags = 0 if len(term) <= 3 else re.IGNORECASE
    return re.search(rf"(?<![A-Za-z0-9+#]){re.escape(term)}(?![A-Za-z0-9+#])", text, flags) is not None


def years_of_experience(text: str) -> int | None:
    explicit = [int(match) for match in EXPLICIT_YEARS.findall(text) if int(match) < 50]
    if explicit:
        return max(explicit)
    current = datetime.now(timezone.utc).year
    spans: list[tuple[int, int]] = []
    for start, end in YEAR_RANGE.findall(text):
        first = int(start)
        last = current if not end.isdigit() else int(end)
        if 1970 <= first <= last <= current:
            spans.append((first, last))
    if not spans:
        return None
    spans.sort()
    merged = [list(spans[0])]
    for first, last in spans[1:]:
        if first <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    # Education ranges inflate this; it is a heuristic shown to the Runner as a suggestion only.
    return min(40, sum(last - first for first, last in merged))


def analyse(text: str) -> dict:
    """Detect skills, interests, education, fields, experience and languages in CV text."""
    tags = taxonomy.interest_tags()
    interests = [slug for slug, tag in tags.items() if _find(text, tag["label"])]
    skills = []
    for skill in COMMON_SKILLS:
        if skill.lower() not in {value.lower() for value in skills} and _find(text, skill):
            skills.append(skill)
    lower = text.lower()
    education_level = next((level for level, pattern in EDUCATION_PATTERNS if re.search(pattern, lower)), None)
    fields = sorted({tags[slug]["field"] for slug in interests} | {field for field, words in FIELD_KEYWORDS.items() if any(_find(lower, word) for word in words)})
    languages = [language for language in LANGUAGES if _find(text, language)]
    if "Nigerian Pidgin" in languages and "Pidgin" in languages:
        languages.remove("Pidgin")
    years = years_of_experience(text)
    if re.search(r"\b(co-?founder|founder|ceo)\b", lower):
        career_stage = "founder"
    elif years is not None and years >= 7:
        career_stage = "mid-career"
    elif re.search(r"\b(undergraduate|current(?:ly)? (?:a )?student|expected graduation|final.year)\b", lower):
        career_stage = "undergraduate"
    elif education_level in {"masters", "phd"} and re.search(r"\b(in progress|ongoing|candidate)\b", lower):
        career_stage = "postgraduate"
    elif years is not None and years >= 1:
        career_stage = "early-career"
    elif education_level in {"bachelors", "masters", "phd"}:
        career_stage = "graduate"
    elif education_level == "secondary":
        career_stage = "secondary"
    else:
        career_stage = None
    return {
        "skills": skills[:40],
        "interests": interests[:20],
        "education_level": education_level,
        "career_stage": career_stage,
        "fields": fields,
        "languages": languages,
        "years_experience": years,
        "summary_chars": len(text),
        "parsed_at": datetime.now(timezone.utc).isoformat(),
    }
