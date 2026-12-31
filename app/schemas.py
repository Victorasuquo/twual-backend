from datetime import datetime
from typing import Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator

from . import taxonomy
from .text_safety import DisplayName, PersonName, SafeEmail, free_text


def _single_line(value: str | None) -> str | None:
    return free_text(value) if isinstance(value, str) else value


def _multi_line(value: str | None) -> str | None:
    return free_text(value, multiline=True) if isinstance(value, str) else value


class RegisterRequest(BaseModel):
    email: SafeEmail
    full_name: PersonName
    password: str = Field(min_length=8, max_length=128)
    accept_terms: bool = Field(default=False, validate_default=True)

    @field_validator("accept_terms")
    @classmethod
    def _terms_required(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("You must accept the Terms and Privacy Policy")
        return value


class LoginRequest(BaseModel):
    email: SafeEmail
    password: str = Field(max_length=128)


class PasswordResetRequest(BaseModel):
    email: SafeEmail


class PasswordResetConfirm(BaseModel):
    token: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=8, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str | None = Field(default=None, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class GoogleExchangeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=256)


class AcceptedResponse(BaseModel):
    status: str = "accepted"
    reset_token: str | None = None
    verification_token: str | None = None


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
    _clean_multi = field_validator('notes', check_fields=False)(_multi_line)
    status: str = Field(default="planned", pattern="^(planned|started|submitted|landed|withdrawn)$")
    notes: str | None = Field(default=None, max_length=2000)


class MoveOpportunityBrief(BaseModel):
    id: str
    title: str
    category: str
    deadline: datetime | None = None
    share_code: str | None = None


class ChecklistItem(BaseModel):
    id: str
    label: str
    done: bool = False


class ChecklistItemIn(BaseModel):
    """A checklist item sent by the client. Omit `id` for a new item; the server assigns one."""

    id: str | None = Field(default=None, max_length=40)
    label: str = Field(min_length=1, max_length=120)
    done: bool = False

    @field_validator("label")
    @classmethod
    def _label_not_blank(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("Checklist items need a label")
        return value


class MoveResponse(MoveRequest):
    id: str
    opportunity_id: str
    updated_at: datetime | None = None
    remind_at: datetime | None = None
    checklist: list[ChecklistItem] = Field(default_factory=list)
    opportunity: MoveOpportunityBrief | None = None


class TrailUpdate(BaseModel):
    _clean_multi = field_validator('notes', check_fields=False)(_multi_line)
    """PATCH /trail/{opportunity_id}: only the fields sent are changed. remind_at null clears it."""

    status: str | None = Field(default=None, pattern="^(planned|started|submitted|landed|withdrawn)$")
    notes: str | None = Field(default=None, max_length=2000)
    remind_at: datetime | None = None
    checklist: list[ChecklistItemIn] | None = Field(default=None, max_length=30)


class TrackerOrganisation(BaseModel):
    id: str
    name: str
    slug: str | None = None
    logo_url: str | None = None
    verified: bool = False


class TrackerOpportunity(BaseModel):
    id: str
    title: str
    category: str
    location: str
    deadline: datetime | None = None
    application_url: str
    share_code: str | None = None
    status: str
    organisation: TrackerOrganisation | None = None
    source_name: str | None = None


class TrackerMove(BaseModel):
    id: str
    status: str
    notes: str | None = None
    updated_at: datetime | None = None
    remind_at: datetime | None = None
    reminder_sent_at: datetime | None = None
    checklist: list[ChecklistItem] = Field(default_factory=list)


class TrackerItem(BaseModel):
    opportunity: TrackerOpportunity
    locked: bool
    locked_at: datetime | None = None
    move: TrackerMove | None = None
    days_left: int | None = None
    urgency: Literal["closed", "today", "this_week", "soon", "later", "none"]


class TrackerNextDeadline(BaseModel):
    opportunity_id: str
    title: str
    deadline: datetime


class TrackerSummary(BaseModel):
    locked: int = 0  # Locked but no Move yet
    planned: int = 0
    started: int = 0
    submitted: int = 0
    landed: int = 0
    withdrawn: int = 0
    active: int = 0  # planned + started + submitted
    closing_this_week: int = 0
    next_deadline: TrackerNextDeadline | None = None


class TrackerResponse(BaseModel):
    items: list[TrackerItem]
    summary: TrackerSummary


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
    _clean_multi = field_validator('summary', check_fields=False)(_multi_line)
    _clean_single = field_validator('title', 'location', 'category', check_fields=False)(_single_line)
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
    _clean_multi = field_validator('description', check_fields=False)(_multi_line)
    _clean_single = field_validator('country', 'organisation_type', check_fields=False)(_single_line)
    name: DisplayName
    organisation_type: str = Field(min_length=2, max_length=80)
    website: AnyHttpUrl | None = None
    description: str | None = Field(default=None, max_length=2000)
    country: str | None = Field(default=None, max_length=120)


class IngestionSourceCreate(BaseModel):
    name: DisplayName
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
    rows: list[SheetSyncRowResponse] = Field(default_factory=list)  # first page (20); more from /rows
    rows_next_offset: int | None = None
    pending_rows: int = 0  # rows still waiting for a decision, across every page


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
    email: SafeEmail
    role: str = Field(default="editor", pattern="^(owner|admin|editor|analyst)$")


class SourceOpportunityUpdate(BaseModel):
    _clean_multi = field_validator('summary', check_fields=False)(_multi_line)
    _clean_single = field_validator('title', 'location', 'category', check_fields=False)(_single_line)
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
    billing_interval: str | None = None  # month | year (NULL on legacy rows = month)
    currency: str | None = None  # NGN | USD (NULL on legacy rows = NGN)
    provider: str | None = None  # paystack | flutterwave


class BillingPriceResponse(BaseModel):
    interval: Literal["month", "year"]
    currency: Literal["NGN", "USD"]
    amount_minor: int  # kobo / cents
    display_amount: str  # "₦11,389", "$0.99"
    monthly_equivalent_minor: int
    monthly_equivalent_display: str
    savings_percent: int = 0  # vs paying monthly for 12 months
    available: bool


class BillingPlanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    code: str
    display_name: str
    # Legacy fields: the monthly NGN price (Free: 0).
    price_minor: int
    currency: str
    interval: str
    features: list
    active: bool
    paystack_configured: bool = False
    available: bool = True  # can be bought now (Free: always True)
    coming_soon: bool = False
    tagline: str | None = None
    prices: list[BillingPriceResponse] = Field(default_factory=list)


class BillingCheckoutRequest(BaseModel):
    """{plan, interval, currency}. ``plan_code`` is the legacy field; alone it means monthly NGN.

    twual_plus is the legacy code and is treated as twual_pro. twual_pro_ai is coming soon and is
    rejected by the endpoint (409).
    """

    plan: str | None = Field(default=None, pattern="^twual_(pro|plus|pro_ai)$")
    plan_code: str | None = Field(default=None, pattern="^twual_(pro|plus|pro_ai)$")
    interval: Literal["month", "year"] = "month"
    currency: Literal["NGN", "USD"] = "NGN"

    @field_validator("interval", mode="before")
    @classmethod
    def _interval(cls, value):
        if isinstance(value, str):
            value = value.strip().lower()
            return {"monthly": "month", "yearly": "year", "annual": "year", "annually": "year"}.get(value, value)
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def _currency(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

    @property
    def requested_plan(self) -> str:
        return self.plan or self.plan_code or "twual_pro"


class BillingCheckoutResponse(BaseModel):
    reference: str
    authorization_url: str
    checkout_session_id: str
    status: str
    provider: str = "paystack"  # paystack | flutterwave: who took this checkout (failover)


class BillingCheckoutStatusResponse(BaseModel):
    reference: str
    status: str
    plan_code: str
    authorization_url: str | None = None
    payment_status: str | None = None
    subscription_status: str | None = None
    entitlement_active: bool = False
    message: str | None = None
    billing_interval: str | None = None
    currency: str | None = None
    amount: int | None = None
    provider: str | None = None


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
    providers: list[dict] = Field(default_factory=list)  # per-provider configuration and circuit state
    checkout_order: list[str] = Field(default_factory=list)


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


# --- Reels, watch tracking, sharing, site metrics (workstream D) ---

REEL_TAG_PATTERN = r"^[\w][\w \-&/+.']{0,39}$"


class ReelSubmit(BaseModel):
    _clean_multi = field_validator('caption', check_fields=False)(_multi_line)
    _clean_single = field_validator('title', check_fields=False)(_single_line)
    url: str = Field(min_length=8, max_length=800)
    title: str | None = Field(default=None, min_length=2, max_length=240)
    caption: str | None = Field(default=None, max_length=2200)
    orientation: str | None = Field(default=None, pattern="^(portrait|landscape)$")
    opportunity_id: str | None = Field(default=None, max_length=36)
    tags: list[str] = Field(default_factory=list, max_length=12)


class AdminReelSubmit(ReelSubmit):
    organisation_id: str | None = Field(default=None, max_length=36)


class ReelUpdate(BaseModel):
    _clean_multi = field_validator('caption', check_fields=False)(_multi_line)
    _clean_single = field_validator('title', check_fields=False)(_single_line)
    title: str | None = Field(default=None, min_length=2, max_length=240)
    caption: str | None = Field(default=None, max_length=2200)
    orientation: str | None = Field(default=None, pattern="^(portrait|landscape)$")
    opportunity_id: str | None = Field(default=None, max_length=36)
    tags: list[str] | None = Field(default=None, max_length=12)


class ReelRejectRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)


class ReelOrganisation(BaseModel):
    id: str
    name: str
    slug: str | None = None
    logo_url: str | None = None
    verified: bool


class ReelOpportunity(BaseModel):
    id: str
    title: str
    share_code: str | None = None  # never sent: opening the opportunity counts against the quota
    deadline: datetime | None = None
    category: str


class ReelStats(BaseModel):
    views: int = 0
    watchers_now: int = 0


class ReelResponse(BaseModel):
    id: str
    share_code: str
    provider: str
    provider_video_id: str | None = None  # withheld from logged-out previews
    embed_url: str | None = None
    source_url: str | None = None
    thumbnail_url: str | None = None
    orientation: str
    title: str
    caption: str | None = None
    tags: list[str] = Field(default_factory=list)
    organisation: ReelOrganisation | None = None
    opportunity: ReelOpportunity | None = None
    stats: ReelStats = Field(default_factory=ReelStats)
    requires_sign_in: bool = False


class ManagedReelResponse(ReelResponse):
    status: str
    published_at: datetime | None = None
    created_at: datetime | None = None
    review_note: str | None = None


class ReelFeedResponse(BaseModel):
    items: list[ReelResponse]
    next_cursor: str | None = None


class WatchStartRequest(BaseModel):
    orientation: str = Field(default="portrait", pattern="^(portrait|landscape)$")
    device: str | None = Field(default=None, max_length=120)


class WatchHeartbeatRequest(BaseModel):
    position: float = Field(ge=0, le=86_400)
    duration: float = Field(ge=0, le=86_400)
    playing: bool
    orientation: str | None = Field(default=None, pattern="^(portrait|landscape)$")


class WatchEndRequest(BaseModel):
    position: float | None = Field(default=None, ge=0, le=86_400)
    duration: float | None = Field(default=None, ge=0, le=86_400)
    playing: bool = False
    # sendBeacon cannot set headers, so identity may travel in the body.
    anon_id: str | None = Field(default=None, max_length=64)
    access_token: str | None = Field(default=None, max_length=4096)


class ShareCreate(BaseModel):
    target_type: str = Field(pattern="^(opportunity|reel)$")
    target_id: str = Field(min_length=1, max_length=36)
    channel: str | None = Field(default=None, pattern="^[a-z_]{1,40}$")


class ShareLinkResponse(BaseModel):
    code: str
    url: str
    target_url: str
    target_type: str
    share_code: str


class ShareResolveResponse(BaseModel):
    target_type: str
    share_code: str
    target_url: str


class OgResponse(BaseModel):
    title: str
    description: str
    image: str
    url: str
    target_type: str
    share_code: str
    target_url: str


class SiteMetricsResponse(BaseModel):
    lines: list[str]
    fetched_at: datetime | None = None
    source: str


SOCIAL_KEYS = ("website", "linkedin", "x", "instagram", "facebook", "youtube")
SLUG_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{1,58}[a-z0-9])$"


class OrganisationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _clean_multi = field_validator('description', check_fields=False)(_multi_line)
    _clean_single = field_validator('country', 'organisation_type', check_fields=False)(_single_line)
    name: DisplayName | None = None
    organisation_type: str | None = Field(default=None, min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=2000)
    website: AnyHttpUrl | None = None
    country: str | None = Field(default=None, max_length=120)
    contact_email: SafeEmail | None = None
    socials: dict[str, AnyHttpUrl] | None = None
    slug: str | None = Field(default=None, pattern=SLUG_PATTERN)

    @field_validator("socials")
    @classmethod
    def whitelisted_socials(cls, value: dict | None) -> dict | None:
        if value is None:
            return value
        unknown = sorted(set(value) - set(SOCIAL_KEYS))
        if unknown:
            raise ValueError(f"Unsupported social links: {', '.join(unknown)}")
        for url in value.values():
            if len(str(url)) > 500:
                raise ValueError("Social links must be 500 characters or fewer")
        return value


class MemberRoleUpdate(BaseModel):
    role: str = Field(pattern="^(owner|admin|editor|analyst)$")


class ReasonRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


class OptionalReasonRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=2000)


class SponsoredUpdate(BaseModel):
    sponsored: bool


class AdminOrganisationCreate(OrganisationCreate):
    owner_email: SafeEmail
    contact_email: SafeEmail | None = None
    verify: bool = False


class CollectionCreate(BaseModel):
    title: str = Field(min_length=2, max_length=180)
    slug: str | None = Field(default=None, pattern=SLUG_PATTERN)
    description: str | None = Field(default=None, max_length=2000)
    kind: str = Field(default="bucket", pattern="^(bucket|weekly_top)$")
    published: bool = False
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    opportunity_ids: list[str] = Field(default_factory=list, max_length=200)


class CollectionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=2, max_length=180)
    slug: str | None = Field(default=None, pattern=SLUG_PATTERN)
    description: str | None = Field(default=None, max_length=2000)
    kind: str | None = Field(default=None, pattern="^(bucket|weekly_top)$")
    published: bool | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None


class CollectionItemsUpdate(BaseModel):
    opportunity_ids: list[str] = Field(max_length=200)


class OpportunityPage(BaseModel):
    items: list[OpportunityResponse]
    next_offset: int | None = None
    total: int | None = None
    status_counts: dict[str, int] | None = None  # every post by status (Source portal), not just this page


class IngestionCandidatePage(BaseModel):
    items: list[IngestionCandidateResponse]
    next_offset: int | None = None
    total: int | None = None


class SheetSyncRowPage(BaseModel):
    items: list[SheetSyncRowResponse]
    next_offset: int | None = None
    total: int | None = None
