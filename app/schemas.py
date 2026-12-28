from datetime import datetime
from typing import Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, EmailStr, Field, field_validator

from . import taxonomy


class RegisterRequest(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=160)
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str | None = None
    verification_token: str | None = None
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str


class ActionTokenRequest(BaseModel):
    token: str


class MoveRequest(BaseModel):
    status: str = Field(default="planned", pattern="^(planned|started|submitted|landed|withdrawn)$")
    notes: str | None = Field(default=None, max_length=2000)


class MoveOpportunityBrief(BaseModel):
    id: str
    title: str
    category: str
    deadline: datetime | None = None
    share_code: str | None = None


class MoveResponse(MoveRequest):
    id: str
    opportunity_id: str
    updated_at: datetime | None = None
    opportunity: MoveOpportunityBrief | None = None


class MoveStepResponse(BaseModel):
    id: str
    status: str
    notes: str | None = None
    created_at: datetime


class FeedbackRequest(BaseModel):
    action: str = Field(pattern="^(dismiss|not_relevant|seen)$")


class ResumeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    filename: str
    size_bytes: int
    parse_status: str
    extracted_facts: dict


class NotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    notification_type: str
    title: str
    body: str
    data: dict
    read_at: datetime | None
    created_at: datetime


def _clean_list(values: list[str] | None, *, limit: int, max_len: int) -> list[str] | None:
    if values is None:
        return None
    seen: list[str] = []
    for value in values:
        value = str(value).strip()[:max_len]
        if value and value.lower() not in {item.lower() for item in seen}:
            seen.append(value)
    return seen[:limit]


class ProfileUpdate(BaseModel):
    """Partial profile update: only the fields sent are changed (exclude_unset)."""

    nationality: str | None = Field(default=None, max_length=80)
    location: str | None = Field(default=None, max_length=120)
    career_stage: str | None = None
    education_level: str | None = None
    interests: list[str] | None = None
    skills: list[str] | None = None
    constraints: dict | None = None

    @field_validator("interests")
    @classmethod
    def _interests(cls, values: list[str] | None) -> list[str] | None:
        values = _clean_list(values, limit=40, max_len=80)
        if values is None:
            return None
        slugs: list[str] = []
        for value in values:
            slug = taxonomy.normalise_interest(value)
            if not slug:
                raise ValueError(f"Unknown interest '{value}'. Choose categories or tags from /taxonomy")
            if slug not in slugs:
                slugs.append(slug)
        return slugs

    @field_validator("skills")
    @classmethod
    def _skills(cls, values: list[str] | None) -> list[str] | None:
        return _clean_list(values, limit=60, max_len=60)

    @field_validator("career_stage")
    @classmethod
    def _stage(cls, value: str | None) -> str | None:
        if not value:
            return None
        slug = taxonomy.normalise_career_stage(value)
        if not slug:
            raise ValueError("Unknown career stage. Choose one from /taxonomy")
        return slug

    @field_validator("education_level")
    @classmethod
    def _education(cls, value: str | None) -> str | None:
        if not value:
            return None
        slug = taxonomy.slugify(value)
        if slug not in taxonomy.EDUCATION_SLUGS:
            raise ValueError("Unknown education level. Choose one from /taxonomy")
        return slug

    @field_validator("nationality", "location")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return value.strip() or None if value else None


class ProfileResponse(BaseModel):
    id: str | None = None
    nationality: str | None = None
    location: str | None = None
    career_stage: str | None = None
    education_level: str | None = None
    interests: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    constraints: dict = Field(default_factory=dict)
    completion_percent: int = 0


class ResumeApplyRequest(BaseModel):
    skills: list[str] | None = None
    interests: list[str] | None = None
    career_stage: str | None = None
    education_level: str | None = None

    _interests = field_validator("interests")(ProfileUpdate._interests.__func__)
    _skills = field_validator("skills")(ProfileUpdate._skills.__func__)
    _stage = field_validator("career_stage")(ProfileUpdate._stage.__func__)
    _education = field_validator("education_level")(ProfileUpdate._education.__func__)


class OnboardingResponse(BaseModel):
    completion_percent: int
    nationality: str | None = None
    location: str | None = None
    career_stage: str | None = None
    education_level: str | None = None
    missing_fields: list[str] = Field(default_factory=list)
    can_enter_line: bool
    interests: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    constraints: dict = Field(default_factory=dict)
    latest_resume: ResumeResponse | None = None


class OnboardingUpdate(BaseModel):
    profile: ProfileUpdate | None = None
    constraints: dict | None = None


class OpportunityCreate(BaseModel):
    title: str = Field(min_length=5, max_length=240)
    summary: str = Field(min_length=20)
    category: str
    location: str = "Nigeria"
    application_url: AnyHttpUrl
    source_url: AnyHttpUrl
    deadline: datetime | None = None
    benefits: list[str] = Field(default_factory=list)
    eligibility: dict = Field(default_factory=dict)


class OpportunityResponse(OpportunityCreate):
    model_config = ConfigDict(from_attributes=True)
    id: str
    status: str
    verification_label: str
    fit_score: int | None = None
    fit_reason: str | None = None
    subcategory: str | None = None
    source: dict = Field(default_factory=dict)
    media: list[dict] = Field(default_factory=list)
    deadline_status: str = "open"
    effort: dict = Field(default_factory=dict)
    value: dict = Field(default_factory=dict)
    where: dict = Field(default_factory=dict)
    level: str | None = None
    required_documents: list[str] = Field(default_factory=list)
    application_steps: list[str] = Field(default_factory=list)
    matched_factors: list[str] = Field(default_factory=list)
    missing_requirements: list[str] = Field(default_factory=list)
    is_locked: bool = False  # saved in the Runner's Locker
    share_code: str | None = None
    sponsored: bool = False
    published_at: datetime | None = None
    organisation: dict | None = None  # {id, name, slug, logo_url, verified}
    locked: Literal[False] = False  # quota teaser flag; full items are never locked


class LineTeaser(BaseModel):
    """An opportunity beyond today's free quota: enough to tempt, nothing to act on."""

    id: str
    locked: Literal[True] = True
    category: str
    location: str
    deadline: datetime | None = None
    organisation: dict | None = None  # {name, logo_url}
    title_hint: str


class LineResponse(BaseModel):
    items: list[OpportunityResponse | LineTeaser]
    quota: dict
    next_offset: int | None = None


class OrganisationCreate(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    organisation_type: str
    website: AnyHttpUrl | None = None


class IngestionSourceCreate(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    source_url: AnyHttpUrl
    source_type: str = Field(default="official_web", pattern="^(official_web|rss|api|manual)$")


class IngestionCandidateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    source_url: str
    title: str
    summary: str
    category: str
    location: str
    application_url: str
    deadline: datetime | None
    benefits: list
    eligibility: dict
    confidence: int
    status: str
    duplicate_of: str | None
    raw_snapshot_ref: str | None


class SheetSyncConfigResponse(BaseModel):
    enabled: bool
    spreadsheet_id: str
    source_url: str
    sheet_name: str
    last_synced_at: datetime | None = None


class SheetSyncRunResponse(BaseModel):
    id: str
    spreadsheet_id: str
    source_url: str
    sheet_name: str
    status: str
    total_rows: int
    candidate_rows: int
    rejected_rows: int
    duplicate_rows: int
    warning_rows: int
    error_message: str | None = None
    started_at: datetime
    completed_at: datetime | None = None


class SheetSyncRowResponse(BaseModel):
    id: str
    run_id: str
    row_number: int
    sheet_record_id: str | None
    dedupe_key: str
    title: str
    provider: str
    status: str
    candidate_id: str | None
    image_url: str | None
    normalized_data: dict
    validation_errors: list
    warnings: list


class SheetSyncRunDetailResponse(SheetSyncRunResponse):
    rows: list[SheetSyncRowResponse] = Field(default_factory=list)


class TrustReportCreate(BaseModel):
    reason: str = Field(pattern="^(scam|payment_demand|incorrect_deadline|expired|misleading|broken_link|other)$")
    details: str | None = Field(default=None, max_length=3000)


class TrustReportResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    opportunity_id: str
    reason: str
    details: str | None
    status: str
    resolution: str | None


class OrganisationEvidenceCreate(BaseModel):
    evidence_type: str = Field(pattern="^(cac|institutional_website|staff_page|staff_id|other)$")
    reference: str = Field(min_length=3, max_length=800)


class OrganisationInviteCreate(BaseModel):
    email: EmailStr
    role: str = Field(default="editor", pattern="^(owner|admin|editor|analyst)$")


class SourceOpportunityUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=5, max_length=240)
    summary: str | None = Field(default=None, min_length=20)
    category: str | None = None
    location: str | None = None
    application_url: AnyHttpUrl | None = None
    source_url: AnyHttpUrl | None = None
    deadline: datetime | None = None
    benefits: list[str] | None = None
    eligibility: dict | None = None


class OpportunityEventCreate(BaseModel):
    event_type: str = Field(pattern="^(impression|qualified_view|click|lock|move|landing|share)$")
    metadata: dict = Field(default_factory=dict)


class SubscriptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    plan_code: str
    status: str
    provider_subscription_ref: str | None
    current_period_end: datetime | None = None
    cancel_at_period_end: bool = False
    cancelled_at: datetime | None = None
    last_payment_status: str | None = None


class BillingPlanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    code: str
    display_name: str
    price_minor: int
    currency: str
    interval: str
    features: list
    active: bool
    paystack_configured: bool = False


class BillingCheckoutRequest(BaseModel):
    plan_code: str = Field(default="twual_plus", pattern="^twual_plus$")


class BillingCheckoutResponse(BaseModel):
    reference: str
    authorization_url: str
    checkout_session_id: str
    status: str


class BillingCheckoutStatusResponse(BaseModel):
    reference: str
    status: str
    plan_code: str
    authorization_url: str | None = None
    payment_status: str | None = None
    subscription_status: str | None = None
    entitlement_active: bool = False
    message: str | None = None


class BillingPaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    reference: str
    amount: int
    currency: str
    channel: str | None
    status: str
    paid_at: datetime | None
    receipt_url: str | None = None


class BillingSummaryResponse(BaseModel):
    current_plan: BillingPlanResponse
    subscription: SubscriptionResponse | None
    entitlement_active: bool
    pending_checkout: bool
    latest_payment_status: str | None
    next_billing_date: datetime | None


class BillingAdminHealthResponse(BaseModel):
    configured: bool
    environment: str
    plan_code_configured: bool
    webhook_url_configured: bool
    last_received_webhook: datetime | None = None
    last_processed_webhook: datetime | None = None
    failed_webhook_count: int
    duplicate_event_count: int
    pending_payment_count: int
    failed_payment_count: int
    subscription_states: dict[str, int]


class EmailPreferenceUpdate(BaseModel):
    transactional: bool | None = None
    opportunity_digest: bool | None = None
    deadline_reminders: bool | None = None
    source_updates: bool | None = None


class AccountDeletionRequest(BaseModel):
    confirmation: str = Field(pattern="^DELETE MY ACCOUNT$")


class TwualOpenSeatCreate(BaseModel):
    sponsor: str = Field(min_length=2, max_length=180)
    total_seats: int = Field(gt=0, le=1_000_000)


class TwualOpenAllocateRequest(BaseModel):
    user_id: str
