from datetime import datetime, timedelta, timezone

from app.models import Opportunity, RunnerProfile
from app.services import calculate_fit


def test_fit_score_rewards_profile_overlap() -> None:
    profile = RunnerProfile(location="Uyo", interests=["Fellowships"], skills=["research"])
    opportunity = Opportunity(
        title="Research fellowship",
        summary="A fellowship for research and public impact.",
        category="Fellowships",
        location="Uyo, Nigeria",
        application_url="https://example.com/apply",
        source_url="https://example.com",
        deadline=datetime.now(timezone.utc) + timedelta(days=10),
    )
    assert calculate_fit(profile, opportunity) > 50


def test_expired_opportunity_gets_zero_fit() -> None:
    profile = RunnerProfile(interests=["Work"])
    opportunity = Opportunity(
        title="Work opportunity",
        summary="A current work opportunity.",
        category="Work",
        location="Nigeria",
        application_url="https://example.com/apply",
        source_url="https://example.com",
        deadline=datetime.now(timezone.utc) - timedelta(days=1),
    )
    assert calculate_fit(profile, opportunity) == 0
