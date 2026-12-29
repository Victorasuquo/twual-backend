"""Canonical Runner taxonomy: categories, interest tags, career stages, education levels, locations.

Served unauthenticated at GET /taxonomy. Onboarding validates against it, `services.calculate_fit`
ranks with it and `cv_parse` matches CV text to it. Values are stored on the profile as slugs.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


CATEGORIES: list[dict[str, str]] = [
    {"slug": "scholarship", "label": "Scholarship", "description": "Funded study: tuition, stipends and full scholarships."},
    {"slug": "fellowship", "label": "Fellowship", "description": "Paid or funded programmes for leadership, research or practice."},
    {"slug": "job", "label": "Job", "description": "Full-time, part-time and contract roles."},
    {"slug": "internship", "label": "Internship", "description": "Short paid or credit-bearing work placements."},
    {"slug": "graduate-programme", "label": "Graduate Programme", "description": "Structured entry-level programmes for recent graduates."},
    {"slug": "grant", "label": "Grant", "description": "Non-repayable funding for projects, research or travel."},
    {"slug": "accelerator", "label": "Accelerator", "description": "Time-bound programmes that help startups grow, often with funding."},
    {"slug": "incubator", "label": "Incubator", "description": "Early-stage support, space and mentoring for new ventures."},
    {"slug": "competition", "label": "Competition", "description": "Contests, awards and prizes for ideas or work."},
    {"slug": "hackathon", "label": "Hackathon", "description": "Short build events for tech and product solutions."},
    {"slug": "training", "label": "Training", "description": "Courses, bootcamps and skills programmes."},
    {"slug": "research", "label": "Research", "description": "Research positions, calls for papers and research funding."},
    {"slug": "conference", "label": "Conference", "description": "Conferences, summits and speaker calls, often with travel support."},
    {"slug": "volunteering", "label": "Volunteering", "description": "Volunteer and service opportunities."},
    {"slug": "exchange", "label": "Exchange", "description": "Exchange programmes, residencies and cultural visits."},
    {"slug": "funding", "label": "Funding", "description": "Investment, loans and other capital for founders."},
]

# Names that already exist in data (sheet sync, older Line filters, Source forms) mapped to a slug.
CATEGORY_ALIASES: dict[str, str] = {
    "scholarships": "scholarship", "study": "scholarship", "funded education": "scholarship",
    "fellowships": "fellowship", "residency": "exchange", "residencies": "exchange",
    "jobs": "job", "work": "job", "employment": "job", "role": "job",
    "internships": "internship", "graduate program": "graduate-programme", "graduate programmes": "graduate-programme",
    "graduate trainee": "graduate-programme", "grants": "grant", "travel grant": "grant",
    "accelerators": "accelerator", "incubators": "incubator", "competitions": "competition",
    "award": "competition", "awards": "competition", "prize": "competition", "hackathons": "hackathon",
    "bootcamp": "training", "learning": "training", "course": "training", "courses": "training",
    "conferences": "conference", "speaker call": "conference", "summit": "conference",
    "volunteer": "volunteering", "exchanges": "exchange", "capital": "funding", "investment": "funding",
}

INTEREST_FIELDS: list[dict] = [
    {"slug": "tech", "label": "Technology", "tags": ["Software Engineering", "Data Science", "Artificial Intelligence", "Cybersecurity", "Product Design", "Product Management", "Cloud Computing", "Web Development", "Mobile Development"]},
    {"slug": "business", "label": "Business", "tags": ["Entrepreneurship", "Marketing", "Sales", "Operations", "Supply Chain", "Consulting"]},
    {"slug": "finance", "label": "Finance", "tags": ["Accounting", "Banking", "Fintech", "Investment", "Economics"]},
    {"slug": "health", "label": "Health", "tags": ["Medicine", "Nursing", "Public Health", "Pharmacy", "Mental Health", "Global Health"]},
    {"slug": "law", "label": "Law", "tags": ["Law", "Human Rights", "Policy Advocacy"]},
    {"slug": "arts-media", "label": "Arts and Media", "tags": ["Journalism", "Film", "Photography", "Creative Writing", "Music", "Fashion", "Visual Arts"]},
    {"slug": "agriculture", "label": "Agriculture", "tags": ["Agriculture", "Agribusiness", "Food Security"]},
    {"slug": "energy", "label": "Energy", "tags": ["Renewable Energy", "Oil and Gas", "Energy Access"]},
    {"slug": "education", "label": "Education", "tags": ["Teaching", "EdTech", "Education Policy"]},
    {"slug": "public-policy", "label": "Public Policy", "tags": ["Public Policy", "Governance", "International Development", "International Relations"]},
    {"slug": "engineering", "label": "Engineering", "tags": ["Civil Engineering", "Mechanical Engineering", "Electrical Engineering", "Chemical Engineering", "Robotics"]},
    {"slug": "science", "label": "Science", "tags": ["Biology", "Chemistry", "Physics", "Mathematics", "Environmental Science"]},
    {"slug": "climate", "label": "Climate", "tags": ["Climate Action", "Sustainability", "Conservation"]},
    {"slug": "social-impact", "label": "Social Impact", "tags": ["Social Entrepreneurship", "Gender Equality", "Youth Development", "Community Development"]},
]

CAREER_STAGES: list[dict[str, str]] = [
    {"slug": "secondary", "label": "Secondary school"},
    {"slug": "undergraduate", "label": "Undergraduate"},
    {"slug": "graduate", "label": "Recent graduate"},
    {"slug": "postgraduate", "label": "Postgraduate"},
    {"slug": "early-career", "label": "Early career"},
    {"slug": "mid-career", "label": "Mid career"},
    {"slug": "founder", "label": "Founder"},
]
CAREER_STAGE_ALIASES = {
    "student": "undergraduate", "researcher": "postgraduate", "career switcher": "early-career",
    "mid-career": "mid-career", "nysc": "graduate", "corps member": "graduate", "entrepreneur": "founder",
}

EDUCATION_LEVELS: list[dict[str, str]] = [
    {"slug": "secondary", "label": "Secondary (SSCE/WAEC)"},
    {"slug": "diploma", "label": "Diploma / OND / HND"},
    {"slug": "bachelors", "label": "Bachelor's degree"},
    {"slug": "masters", "label": "Master's degree"},
    {"slug": "phd", "label": "PhD / Doctorate"},
    {"slug": "none", "label": "No formal qualification"},
]

# Every country (ISO 3166-1) with its top-level states/regions (ISO 3166-2), generated once into
# app/data/countries.json. Nigeria keeps Twual's own state names ("FCT Abuja") so saved profiles match.
_COUNTRY_DATA: list[dict] = json.loads((Path(__file__).parent / "data" / "countries.json").read_text("utf-8"))["countries"]
COUNTRIES: list[dict] = [
    {"code": row["code"], "name": row["name"], "region_label": row["region_label"], "has_regions": bool(row["regions"])}
    for row in _COUNTRY_DATA
]
COUNTRY_REGIONS: dict[str, list[str]] = {row["code"]: row["regions"] for row in _COUNTRY_DATA}
COUNTRY_BY_NAME: dict[str, dict] = {row["name"].lower(): row for row in COUNTRIES}

NIGERIAN_STATES = COUNTRY_REGIONS["NG"]
LOCATIONS: list[dict[str, str]] = [
    *({"slug": slugify(state), "label": state, "kind": "state"} for state in NIGERIAN_STATES),
    {"slug": "remote", "label": "Anywhere / Remote", "kind": "scope"},
    {"slug": "africa", "label": "Africa-wide", "kind": "scope"},
    {"slug": "worldwide", "label": "Worldwide", "kind": "scope"},
]

# Nationality is stored as a country name ("Nigeria"). Older profiles stored an adjective ("Nigerian");
# both resolve to the same country.
NATIONALITIES = [row["name"] for row in COUNTRIES]
NATIONALITY_COUNTRY = {
    "nigerian": "nigeria", "ghanaian": "ghana", "kenyan": "kenya", "south african": "south africa",
    "cameroonian": "cameroon", "beninese": "benin", "togolese": "togo", "ivorian": "côte d'ivoire",
    "senegalese": "senegal", "ugandan": "uganda", "tanzanian": "tanzania", "rwandan": "rwanda",
    "ethiopian": "ethiopia", "egyptian": "egypt", "zambian": "zambia", "zimbabwean": "zimbabwe",
    "cote d'ivoire": "côte d'ivoire", "ivory coast": "côte d'ivoire", "drc": "dr congo",
    "democratic republic of the congo": "dr congo", "uk": "united kingdom", "usa": "united states",
    "us": "united states", "united states of america": "united states",
}
LEGACY_NATIONALITIES = {
    "Nigerian": "Nigeria", "Ghanaian": "Ghana", "Kenyan": "Kenya", "South African": "South Africa",
    "Cameroonian": "Cameroon", "Beninese": "Benin", "Togolese": "Togo", "Ivorian": "Côte d'Ivoire",
    "Senegalese": "Senegal", "Ugandan": "Uganda", "Tanzanian": "Tanzania", "Rwandan": "Rwanda",
    "Ethiopian": "Ethiopia", "Egyptian": "Egypt", "Zambian": "Zambia", "Zimbabwean": "Zimbabwe",
}
_AFRICA_CODES = {
    "DZ", "AO", "BJ", "BW", "BF", "BI", "CV", "CM", "CF", "TD", "KM", "CG", "CD", "CI", "DJ", "EG", "GQ", "ER",
    "SZ", "ET", "GA", "GM", "GH", "GN", "GW", "KE", "LS", "LR", "LY", "MG", "MW", "ML", "MR", "MU", "MA", "MZ",
    "NA", "NE", "NG", "RW", "ST", "SN", "SC", "SL", "SO", "ZA", "SS", "SD", "TZ", "TG", "TN", "UG", "ZM", "ZW",
    "EH", "RE", "YT", "SH",
}
AFRICAN_COUNTRIES = {row["name"].lower() for row in COUNTRIES if row["code"] in _AFRICA_CODES} | {
    "cote d'ivoire", "ivory coast", "congo", "drc", "democratic republic of the congo", "swaziland",
    "cape verde", "western sahara",
}


def regions(code: str) -> dict | None:
    """The states/regions of one country, by ISO alpha-2 code; None for an unknown code."""
    key = code.strip().upper()
    if key not in COUNTRY_REGIONS:
        return None
    row = next(item for item in COUNTRIES if item["code"] == key)
    return {**row, "regions": COUNTRY_REGIONS[key]}


@lru_cache
def interest_tags() -> dict[str, dict[str, str]]:
    """slug -> {slug, label, field}"""
    return {slugify(tag): {"slug": slugify(tag), "label": tag, "field": field["slug"]} for field in INTEREST_FIELDS for tag in field["tags"]}


CATEGORY_SLUGS = {item["slug"] for item in CATEGORIES}
CAREER_STAGE_SLUGS = {item["slug"] for item in CAREER_STAGES}
EDUCATION_SLUGS = {item["slug"] for item in EDUCATION_LEVELS}
LOCATION_LABELS = {item["label"] for item in LOCATIONS}


def normalise_category(value: str | None) -> str | None:
    """Map any category spelling in data (e.g. 'Jobs', 'Travel grant', 'Graduate Programme') to a slug."""
    if not value:
        return None
    raw = value.strip().lower()
    slug = slugify(raw)
    if slug in CATEGORY_SLUGS:
        return slug
    if raw in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[raw]
    if raw.endswith("s") and slugify(raw[:-1]) in CATEGORY_SLUGS:
        return slugify(raw[:-1])
    return None


def category_label(slug: str | None) -> str | None:
    return next((item["label"] for item in CATEGORIES if item["slug"] == slug), None)


def category_names(slug: str) -> list[str]:
    """Every stored spelling that normalises to this slug, for SQL `IN` filters."""
    label = category_label(slug) or slug
    names = {slug, label.lower(), f"{label.lower()}s", *(alias for alias, target in CATEGORY_ALIASES.items() if target == slug)}
    return sorted(names)


def normalise_career_stage(value: str | None) -> str | None:
    if not value:
        return None
    raw = value.strip().lower()
    slug = slugify(raw)
    if slug in CAREER_STAGE_SLUGS:
        return slug
    if raw in CAREER_STAGE_ALIASES:
        return CAREER_STAGE_ALIASES[raw]
    return next((item["slug"] for item in CAREER_STAGES if item["label"].lower() == raw), None)


def normalise_interest(value: str) -> str | None:
    """An interest is either a category slug or an interest-tag slug."""
    category = normalise_category(value)
    if category:
        return category
    slug = slugify(value)
    if slug in interest_tags():
        return slug
    return next((tag["slug"] for tag in interest_tags().values() if tag["label"].lower() == value.strip().lower()), None)


def interest_label(slug: str) -> str:
    return category_label(slug) or interest_tags().get(slug, {}).get("label") or slug.replace("-", " ")


def as_dict() -> dict:
    return {
        "categories": CATEGORIES,
        "interest_fields": [{"slug": field["slug"], "label": field["label"], "tags": [{"slug": slugify(tag), "label": tag} for tag in field["tags"]]} for field in INTEREST_FIELDS],
        "career_stages": CAREER_STAGES,
        "education_levels": EDUCATION_LEVELS,
        "locations": LOCATIONS,
        "nationalities": NATIONALITIES,
        "countries": COUNTRIES,
        "legacy_nationalities": LEGACY_NATIONALITIES,
    }
