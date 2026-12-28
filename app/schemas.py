from datetime import datetime

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, EmailStr, Field, field_validator


class RegisterRequest(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=160)
    password: str = Field(min_length=8, max_length=128)
    accept_terms: bool = Field(default=False, validate_default=True)

    @field_validator("accept_terms")
    @classmethod
    def _terms_required(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("You must accept the Terms and Privacy Policy")
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class PasswordResetRequest(BaseModel):
    email: EmailStr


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
    status: str = Field(default="planned", pattern="^(planned|started|submitted|landed|withdrawn)$")
    notes: str | None = Field(default=None, max_length=2000)


class MoveResponse(MoveRequest):
    id: str
    opportunity_id: str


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


class ProfileUpdate(BaseModel):
    nationality: str | None = None
    location: str | None = None
    career_stage: str | None = None
    interests: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    constraints: dict = Field(default_factory=dict)


class OnboardingResponse(BaseModel):
    completion_percent: int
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
    is_locked: bool = False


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
