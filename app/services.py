"""Line ranking: an explainable, taxonomy-aware fit score for one Runner and one opportunity.

Weights (max 100, capped at 99 so nothing reads as a guarantee):
  category interest 35, skills and interest tags found in the listing 30,
  location and nationality eligibility 20, career stage or education level 15.
Hard eligibility gates run first: an opportunity that explicitly lists nationalities or countries
the Runner is not part of scores 0, and the reason says why.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import taxonomy
from .models import Opportunity, RunnerProfile

NATIONALITY_KEYS = ("nationality", "nationalities", "countries", "country", "eligible_countries", "citizenship")
LEVEL_KEYS = ("education_level", "level", "career_stage", "qualification_status", "experience_level", "target_audience")
OPEN_SCOPES = ("remote", "online", "virtual", "anywhere", "worldwide", "global", "international")

# Text that signals a level; matched against the opportunity's level requirements.
STAGE_TERMS: dict[str, tuple[str, ...]] = {
    "secondary": ("secondary", "high school", "ssce", "waec"),
    "undergraduate": ("undergraduate", "student", "bachelor", "first degree"),
    "graduate": ("graduate", "nysc", "recent graduate", "bachelor"),
    "postgraduate": ("postgraduate", "master", "msc", "mba", "phd", "doctoral"),
    "early-career": ("early career", "early-career", "entry level", "entry-level", "young professional", "graduate"),
    "mid-career": ("mid career", "mid-career", "experienced", "senior", "professional"),
    "founder": ("founder", "startup", "entrepreneur", "business owner"),
}
EDUCATION_TERMS: dict[str, tuple[str, ...]] = {
    "secondary": ("secondary", "ssce", "waec", "high school"),
    "diploma": ("diploma", "ond", "hnd"),
    "bachelors": ("bachelor", "undergraduate", "first degree", "bsc", "b.sc", "graduate"),
    "masters": ("master", "msc", "m.sc", "mba", "postgraduate"),
    "phd": ("phd", "doctoral", "doctorate"),
}


@dataclass
class FitResult:
    score: int
    reason: str
    matched_factors: list[str] = field(default_factory=list)
    missing_requirements: list[str] = field(default_factory=list)


def _text(value: object) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (list, tuple, set)):
        return " ".join(_text(item) for item in value)
    if isinstance(value, dict):
        return " ".join(_text(item) for item in value.values())
    return str(value)


def _contains(haystack: str, needle: str) -> bool:
    needle = needle.strip().lower()
    if not needle:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None


def _as_list(value: object) -> list[str]:
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [part.strip() for part in re.split(r"[,;/]| and ", str(value)) if part.strip()]


def profile_country(profile: RunnerProfile | None) -> str | None:
    """The Runner's country, from nationality ('Nigerian' -> 'nigeria') or a country name."""
    if not profile or not profile.nationality:
        return None
    raw = profile.nationality.strip().lower()
    return taxonomy.NATIONALITY_COUNTRY.get(raw, raw)


def nationality_matches(requirement: object, profile: RunnerProfile | None) -> bool | None:
    """True/False when the requirement names countries; None when it is not a country list."""
    allowed = [item.lower() for item in _as_list(requirement)]
    if not allowed:
        return None
    country = profile_country(profile)
    if not country:
        return False
    nationality = (profile.nationality or "").strip().lower() if profile else ""
    for item in allowed:
        if item in {country, nationality} or taxonomy.NATIONALITY_COUNTRY.get(item) == country:
            return True
        if item in {"africa", "african", "africa-wide", "african countries", "sub-saharan africa"} and country in taxonomy.AFRICAN_COUNTRIES:
            return True
        if item in {"all", "any", "worldwide", "global", "all countries", "international"}:
            return True
    return False


def _deadline_passed(opportunity: Opportunity) -> bool:
    deadline = opportunity.deadline
    if deadline and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return bool(deadline and deadline < datetime.now(timezone.utc))


def _profile_interests(profile: RunnerProfile) -> tuple[set[str], list[str]]:
    """Split saved interests into category slugs and tag labels."""
    categories: set[str] = set()
    tags: list[str] = []
    for value in profile.interests or []:
        slug = taxonomy.normalise_interest(str(value))
        if slug in taxonomy.CATEGORY_SLUGS:
            categories.add(slug)
        elif slug:
            tags.append(taxonomy.interest_label(slug))
        else:
            tags.append(str(value))
    return categories, tags


def fit_details(profile: RunnerProfile | None, opportunity: Opportunity) -> FitResult:
    if _deadline_passed(opportunity):
        return FitResult(0, "This opportunity has closed.", [], ["deadline passed"])
    if not profile:
        return FitResult(0, "Complete your profile to improve this match.")
    eligibility = opportunity.eligibility or {}
    matched: list[str] = []
    missing: list[str] = []

    # Hard gate: explicit nationality / country lists.
    for key in NATIONALITY_KEYS:
        if key in eligibility:
            result = nationality_matches(eligibility[key], profile)
            if result is False:
                names = ", ".join(_as_list(eligibility[key]))
                who = profile.nationality or "your nationality"
                reason = f"Open only to applicants from {names}; your profile says {who}." if profile.nationality else f"Open only to applicants from {names}. Add your nationality to check."
                return FitResult(0, reason, [], ["nationality"])
            if result:
                matched.append("nationality")
                break
    country = profile_country(profile)
    if eligibility.get("nigeria_eligible") is False and country == "nigeria" and eligibility.get("africa_eligible") is not True:
        return FitResult(0, "This listing is not open to applicants from Nigeria.", [], ["nationality"])

    score = 0
    category_slug = taxonomy.normalise_category(opportunity.category)
    interest_categories, tag_labels = _profile_interests(profile)
    if category_slug and category_slug in interest_categories:
        score += 35
        matched.append(f"{taxonomy.category_label(category_slug)} interest")

    haystack = f"{opportunity.title} {opportunity.summary} {_text(eligibility)}".lower()
    terms = [*tag_labels, *(str(skill) for skill in (profile.skills or []))]
    hits = []
    for term in terms:
        if term.lower() not in {hit.lower() for hit in hits} and _contains(haystack, term):
            hits.append(term)
    if hits:
        score += {1: 15, 2: 24}.get(len(hits), 30)
        matched.extend(hits[:4])

    location_text = f"{opportunity.location} {_text((opportunity.fit_metadata or {}).get('where'))}".lower()
    location_points = 0
    if profile.location and (_contains(location_text, profile.location) or any(_contains(location_text, part) for part in _as_list(profile.location) if len(part) > 3)):
        location_points, label = 20, "your location"
    elif "nationality" in matched:
        location_points, label = 20, "nationality eligibility"
    elif any(_contains(location_text, scope) for scope in OPEN_SCOPES):
        location_points, label = 16, "open to remote applicants"
    elif country and _contains(location_text, country):
        location_points, label = 14, f"open in {country.title()}"
    elif country in taxonomy.AFRICAN_COUNTRIES and (_contains(location_text, "africa") or eligibility.get("africa_eligible") is True):
        location_points, label = 14, "open across Africa"
    elif country == "nigeria" and eligibility.get("nigeria_eligible") is True:
        location_points, label = 14, "open to Nigerians"
    if location_points:
        score += location_points
        if label != "nationality eligibility":  # already listed as "nationality"
            matched.append(label)

    level_text = " ".join(_text(eligibility.get(key)) for key in LEVEL_KEYS).lower()
    level_text = f"{level_text} {_text((opportunity.fit_metadata or {}).get('level'))}".lower().strip()
    stage = taxonomy.normalise_career_stage(profile.career_stage)
    education = (profile.constraints or {}).get("education_level")
    if not level_text:
        score += 8  # no stated level: open eligibility
    else:
        stage_hit = bool(stage and any(_contains(level_text, term) for term in STAGE_TERMS.get(stage, ())))
        education_hit = bool(education and any(_contains(level_text, term) for term in EDUCATION_TERMS.get(str(education), ())))
        if stage_hit or education_hit:
            score += 15
            matched.append("your career stage" if stage_hit else "your education level")
        elif stage or education:
            missing.append("level")
        else:
            missing.append("career stage")

    if not profile.nationality:
        missing.append("nationality")
    score = max(0, min(99, score))
    return FitResult(score, _reason(score, matched, missing), matched, missing)


def _reason(score: int, matched: list[str], missing: list[str]) -> str:
    if score == 0 and not matched:
        return "Complete your profile to improve this match."
    if matched:
        reason = f"Good fit: {', '.join(matched[:3])}"
        if missing:
            reason += f"; check the {missing[0]} requirement"
        return reason + "."
    return "Open eligibility; add interests and skills for a sharper match."


def calculate_fit(profile: RunnerProfile | None, opportunity: Opportunity) -> int:
    """Score only. Kept stable for callers such as the weekly digest."""
    return fit_details(profile, opportunity).score


async def ranked_opportunities(db: AsyncSession, profile: RunnerProfile | None, limit: int = 500) -> list[tuple[Opportunity, int]]:
    """Newest published, still-open opportunities (capped), sorted by fit. Used by digests."""
    now = datetime.now(timezone.utc)
    result = await db.scalars(
        select(Opportunity)
        .where(Opportunity.status == "published", (Opportunity.deadline.is_(None)) | (Opportunity.deadline > now))
        .order_by(Opportunity.created_at.desc())
        .limit(limit)
    )
    ranked = [(item, calculate_fit(profile, item)) for item in result.all()]
    return sorted(ranked, key=lambda row: (row[1], row[0].created_at), reverse=True)
