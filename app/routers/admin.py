import logging
import secrets
from datetime import datetime, timezone

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Response,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..backups import backup_manifest_status
from ..billing import apply_provider_event, configured_paystack_plan_code
from ..config import PAYMENT_PROVIDER_NAMES, get_settings
from ..db import get_db
from ..dependencies import admin_user
from ..ingestion import (
    SourceFetchError,
    content_hash,
    extract_opportunity,
    fetch_source,
    persist_raw_snapshot,
)
from ..models import (
    AuditLog,
    BillingCheckoutSession,
    BillingPayment,
    Collection,
    CollectionItem,
    Entitlement,
    IngestionCandidate,
    IngestionSource,
    Opportunity,
    OpportunityEvent,
    OpportunityStatus,
    Organisation,
    OrganisationVerification,
    PaymentEvent,
    SheetSyncRow,
    SheetSyncRun,
    Subscription,
    TrustReport,
    TwualOpenSeat,
    User,
)
from ..orgs import (
    VERIFIED_LABEL,
    admin_org_item,
    create_invitation,
    email_owners,
    frontend_link,
    invitation_payload,
    reinstate_organisation,
    slugify,
    take_down_organisation,
    unique_slug,
    verify_organisation,
)
from ..orgs import audit as audit_org
from ..payments import (
    ReferenceMismatch,
    breaker,
    check_plans,
    checkout_providers,
    provider_configured,
    verify_reference,
)
from ..payments import environment as payment_environment
from ..payments import label as payment_label
from ..schemas import (
    AdminOrganisationCreate,
    BillingAdminHealthResponse,
    CollectionCreate,
    CollectionItemsUpdate,
    CollectionUpdate,
    IngestionCandidatePage,
    IngestionCandidateResponse,
    IngestionSourceCreate,
    OpportunityPage,
    OpportunityResponse,
    ReasonRequest,
    SheetSyncConfigResponse,
    SheetSyncRowPage,
    SheetSyncRunDetailResponse,
    SheetSyncRunResponse,
    SponsoredUpdate,
    TrustReportResponse,
    TwualOpenAllocateRequest,
    TwualOpenSeatCreate,
)
from ..sheet_sync import candidate_fields, fetch_public_csv, parse_csv, public_csv_url
from ..storage import uses_remote_storage
from ..text_safety import like_pattern
from .collections import collection_opportunities, collection_payload, full_item
from .common import (
    MAX_PAGE,
    PageParams,
    is_expired,
    opportunity_payload,
    paginate,
    publish_ingestion_candidate,
    sheet_sync_row_payload,
    sheet_sync_run_payload,
)
from .health import health

logger = logging.getLogger("twual.admin")
router = APIRouter()


ORG_STATUSES = {"pending", "active", "suspended", "rejected"}


async def _org_or_404(db: AsyncSession, organisation_id: str) -> Organisation:
    org = await db.get(Organisation, organisation_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organisation not found")
    return org


async def _close_verification_case(db: AsyncSession, org: Organisation, user: User, status: str, notes: str | None) -> None:
    case = await db.scalar(select(OrganisationVerification).where(OrganisationVerification.organisation_id == org.id, OrganisationVerification.status == "pending").order_by(OrganisationVerification.created_at.desc()))
    if not case:
        case = OrganisationVerification(organisation_id=org.id, requested_tier="verified")
        db.add(case)
    case.status = status
    case.reviewer_id = user.id
    case.decision_notes = notes
    case.reviewed_at = datetime.now(timezone.utc)


async def _verify(db: AsyncSession, org: Organisation, user: User, tier: str = "verified", notes: str | None = None) -> dict:
    if org.status == "suspended":
        raise HTTPException(status_code=409, detail="Reinstate the organisation before verifying it")
    changes = await verify_organisation(db, org, user, tier)
    await _close_verification_case(db, org, user, "approved", notes)
    await email_owners(db, org, "org_verified", {"link": frontend_link("/partners/dashboard")})
    await db.commit()
    await db.refresh(org)
    return {**(await admin_org_item(db, org)), "changes": changes}


async def _reject(db: AsyncSession, org: Organisation, user: User, reason: str) -> dict:
    changes = await take_down_organisation(db, org, user, reason, status="rejected")
    await _close_verification_case(db, org, user, "rejected", reason)
    await email_owners(db, org, "org_rejected", {"link": frontend_link("/partners/dashboard"), "reason": reason})
    await db.commit()
    await db.refresh(org)
    return {**(await admin_org_item(db, org)), "changes": changes}


@router.post("/admin/organisations", status_code=201)
async def admin_create_organisation(payload: AdminOrganisationCreate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Twual staff onboard an organisation (e.g. a foundation) and invite its owner by email."""
    org = Organisation(
        name=payload.name.strip(), organisation_type=payload.organisation_type.strip(),
        website=str(payload.website) if payload.website else None, description=payload.description,
        country=payload.country, contact_email=str(payload.contact_email or payload.owner_email).lower(),
        slug=await unique_slug(db, payload.name), status="pending", verification_tier="listed", verified=False, socials={},
    )
    db.add(org)
    await db.flush()
    db.add(OrganisationVerification(organisation_id=org.id, requested_tier="verified"))
    audit_org(db, user, "organisation.created_by_admin", org, {"owner_email": str(payload.owner_email).lower()})
    invitation, raw = await create_invitation(db, org, str(payload.owner_email), "owner", user)
    if payload.verify:
        await verify_organisation(db, org, user, "verified")
        await _close_verification_case(db, org, user, "approved", "Verified at creation by Twual staff")
    await db.commit()
    await db.refresh(org)
    return {**(await admin_org_item(db, org)), "invitation": invitation_payload(invitation, raw)}


@router.get("/admin/organisations")
async def admin_organisations(status: str | None = Query(default=None), _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    query = select(Organisation).order_by(Organisation.created_at.desc()).limit(500)
    if status and status != "all":
        if status not in ORG_STATUSES:
            raise HTTPException(status_code=422, detail="Unknown organisation status")
        query = query.where(Organisation.status == status)
    orgs = (await db.scalars(query)).all()
    return [await admin_org_item(db, org) for org in orgs]


@router.get("/admin/organisations/{organisation_id}")
async def admin_organisation(organisation_id: str, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await admin_org_item(db, await _org_or_404(db, organisation_id))


@router.post("/admin/organisations/{organisation_id}/verify")
async def admin_verify_organisation(organisation_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await _verify(db, await _org_or_404(db, organisation_id), user)


@router.post("/admin/organisations/{organisation_id}/reject")
async def admin_reject_organisation(organisation_id: str, payload: ReasonRequest, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    return await _reject(db, await _org_or_404(db, organisation_id), user, payload.reason)


@router.post("/admin/organisations/{organisation_id}/suspend")
async def admin_suspend_organisation(organisation_id: str, payload: ReasonRequest, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    org = await _org_or_404(db, organisation_id)
    if org.status == "suspended":
        raise HTTPException(status_code=409, detail="Organisation is already suspended")
    changes = await take_down_organisation(db, org, user, payload.reason, status="suspended")
    await email_owners(db, org, "org_rejected", {"link": frontend_link("/partners/dashboard"), "reason": f"Your organisation has been suspended: {payload.reason}"})
    await db.commit()
    await db.refresh(org)
    return {**(await admin_org_item(db, org)), "changes": changes}


@router.post("/admin/organisations/{organisation_id}/reinstate")
async def admin_reinstate_organisation(organisation_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    org = await _org_or_404(db, organisation_id)
    if org.status not in {"suspended", "rejected"}:
        raise HTTPException(status_code=409, detail="Only suspended or rejected organisations can be reinstated")
    changes = await reinstate_organisation(db, org, user)
    if org.verified:
        await email_owners(db, org, "org_verified", {"link": frontend_link("/partners/dashboard")})
    await db.commit()
    await db.refresh(org)
    return {**(await admin_org_item(db, org)), "changes": changes}


@router.post("/admin/sources/{source_id}/verify")
async def verify_source(source_id: str, payload: dict[str, str], user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Legacy alias: {decision: approve|reject, notes?, tier?}."""
    org = await _org_or_404(db, source_id)
    decision = payload.get("decision", "approve")
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=422, detail="Decision must be approve or reject")
    if decision == "approve":
        result = await _verify(db, org, user, payload.get("tier") or "verified", payload.get("notes"))
        return {**result, "organisation_id": org.id, "status": "approved"}
    reason = (payload.get("notes") or payload.get("reason") or "").strip()
    if len(reason) < 3:
        raise HTTPException(status_code=422, detail="A rejection reason is required")
    result = await _reject(db, org, user, reason)
    return {**result, "organisation_id": org.id, "status": "rejected"}


@router.get("/admin/source-verifications")
async def source_verifications(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = await db.execute(select(OrganisationVerification, Organisation).join(Organisation, Organisation.id == OrganisationVerification.organisation_id).where(OrganisationVerification.status == "pending").order_by(OrganisationVerification.created_at.asc()))
    return [{"id": case.id, "organisation_id": source.id, "organisation_name": source.name, "requested_tier": case.requested_tier, "status": case.status} for case, source in rows.all()]


@router.post("/admin/twual-open/seats", status_code=201)
async def create_twual_open_seats(payload: TwualOpenSeatCreate, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | int]:
    seats = TwualOpenSeat(sponsor=payload.sponsor, total_seats=payload.total_seats)
    db.add(seats)
    await db.commit()
    return {"id": seats.id, "sponsor": seats.sponsor, "total_seats": seats.total_seats, "allocated_seats": seats.allocated_seats}


@router.post("/admin/twual-open/seats/{seat_id}/allocate")
async def allocate_twual_open_seat(seat_id: str, payload: TwualOpenAllocateRequest, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | int]:
    seats = await db.get(TwualOpenSeat, seat_id)
    user = await db.get(User, payload.user_id)
    if not seats or seats.status != "active":
        raise HTTPException(status_code=404, detail="Active seat pool not found")
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if seats.allocated_seats >= seats.total_seats:
        raise HTTPException(status_code=409, detail="No sponsored seats remain")
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user.id, Entitlement.code == "twual_open", Entitlement.status == "active"))
    if not entitlement:
        db.add(Entitlement(user_id=user.id, code="twual_open", source=seats.sponsor, status="active"))
        seats.allocated_seats += 1
    await db.commit()
    return {"status": "allocated", "seat_pool_id": seats.id, "allocated_seats": seats.allocated_seats}


@router.get("/admin/twual-open/seats")
async def list_twual_open_seats(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.scalars(select(TwualOpenSeat).order_by(TwualOpenSeat.created_at.desc()))
    return [{"id": item.id, "sponsor": item.sponsor, "total_seats": item.total_seats, "allocated_seats": item.allocated_seats, "status": item.status} for item in result.all()]


@router.get("/admin/reviews", response_model=OpportunityPage)
async def reviews(page: PageParams = Depends(), _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityPage:
    query = select(Opportunity).where(Opportunity.status == OpportunityStatus.PENDING_REVIEW).order_by(Opportunity.created_at.asc(), Opportunity.id)
    rows, next_offset, total = await paginate(db, query, page)
    return OpportunityPage(items=[opportunity_payload(item) for item in rows], next_offset=next_offset, total=total)


@router.get("/admin/opportunities", response_model=OpportunityPage)
async def admin_opportunities(
    status: str = Query(default="published", pattern="^(published|pending_review|rejected|paused|expired|all)$"),
    q: str | None = Query(default=None, max_length=120),
    page: PageParams = Depends(),
    _: User = Depends(admin_user),
    db: AsyncSession = Depends(get_db),
) -> OpportunityPage:
    """Admin catalogue, 20 at a time, newest first, with an optional title/organisation search."""
    query = select(Opportunity)
    if status != "all":
        query = query.where(Opportunity.status == status)
    if q and q.strip():
        pattern = like_pattern(q)
        query = query.where(Opportunity.title.ilike(pattern, escape="\\") | Opportunity.category.ilike(pattern, escape="\\") | Opportunity.location.ilike(pattern, escape="\\"))
    query = query.order_by(Opportunity.created_at.desc(), Opportunity.id)
    rows, next_offset, total = await paginate(db, query, page)
    return OpportunityPage(items=[opportunity_payload(item) for item in rows], next_offset=next_offset, total=total)


@router.post("/admin/ingestion/sources", status_code=201)
async def create_ingestion_source(payload: IngestionSourceCreate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    source = IngestionSource(name=payload.name, source_url=str(payload.source_url), source_type=payload.source_type)
    db.add(source)
    await db.flush()
    db.add(AuditLog(actor_id=user.id, action="ingestion_source.created", entity_type="ingestion_source", entity_id=source.id))
    await db.commit()
    return {"id": source.id, "status": "active"}


@router.post("/admin/ingestion/sources/{source_id}/run", response_model=IngestionCandidateResponse, status_code=201)
async def run_ingestion(source_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> IngestionCandidateResponse:
    source = await db.get(IngestionSource, source_id)
    if not source or not source.active:
        raise HTTPException(status_code=404, detail="Ingestion source not found")
    try:
        body, content_type = await fetch_source(source.source_url)
    except SourceFetchError as exc:
        logger.warning("ingestion fetch failed for source %s: %s", source.id, exc)
        raise HTTPException(status_code=502, detail="Source fetch failed. Check that the URL is public and reachable.") from exc
    except Exception as exc:
        logger.exception("ingestion fetch failed for source %s", source.id)
        raise HTTPException(status_code=502, detail="Source fetch failed") from exc
    digest = content_hash(body)
    duplicate = await db.scalar(select(IngestionCandidate).where(IngestionCandidate.content_hash == digest))
    if duplicate:
        raise HTTPException(status_code=409, detail="This source content has already been ingested")
    extracted = extract_opportunity(source.source_url, body, content_type)
    snapshot_ref = await persist_raw_snapshot(source.source_url, body, content_type)
    candidate = IngestionCandidate(
        source_id=source.id,
        source_url=source.source_url,
        content_hash=digest,
        title=extracted.title,
        summary=extracted.summary,
        category=extracted.category,
        location=extracted.location,
        application_url=extracted.application_url,
        deadline=extracted.deadline,
        benefits=extracted.benefits,
        eligibility=extracted.eligibility,
        extraction=extracted.extraction,
        confidence=extracted.confidence,
        raw_snapshot_ref=snapshot_ref,
    )
    db.add(candidate)
    await db.flush()
    source.last_fetched_at = datetime.now(timezone.utc)
    db.add(AuditLog(actor_id=user.id, action="ingestion_candidate.created", entity_type="ingestion_candidate", entity_id=candidate.id, metadata_json={"source_id": source.id, "content_hash": digest}))
    await db.commit()
    await db.refresh(candidate)
    return IngestionCandidateResponse.model_validate(candidate)


@router.get("/admin/ingestion/candidates", response_model=IngestionCandidatePage)
async def ingestion_candidates(page: PageParams = Depends(), _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> IngestionCandidatePage:
    query = select(IngestionCandidate).where(IngestionCandidate.status == "pending_review").order_by(IngestionCandidate.fetched_at.asc(), IngestionCandidate.id)
    rows, next_offset, total = await paginate(db, query, page)
    return IngestionCandidatePage(items=[IngestionCandidateResponse.model_validate(item) for item in rows], next_offset=next_offset, total=total)


@router.get("/admin/sheet-sync/config", response_model=SheetSyncConfigResponse)
async def sheet_sync_config(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> SheetSyncConfigResponse:
    settings = get_settings()
    latest = await db.scalar(select(SheetSyncRun).order_by(SheetSyncRun.started_at.desc()))
    return SheetSyncConfigResponse(
        enabled=settings.google_sheets_sync_enabled,
        spreadsheet_id=settings.google_sheets_spreadsheet_id,
        source_url=settings.google_sheets_source_url,
        sheet_name=settings.google_sheets_opportunities_tab,
        last_synced_at=latest.completed_at if latest and latest.status == "completed" else None,
    )


@router.get("/admin/sheet-sync/runs", response_model=list[SheetSyncRunResponse])
async def sheet_sync_runs(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[SheetSyncRunResponse]:
    result = await db.scalars(select(SheetSyncRun).order_by(SheetSyncRun.started_at.desc()).limit(20))
    return [sheet_sync_run_payload(run) for run in result.all()]


@router.get("/admin/sheet-sync/runs/{run_id}", response_model=SheetSyncRunDetailResponse)
async def sheet_sync_run_detail(run_id: str, _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> SheetSyncRunDetailResponse:
    run = await db.get(SheetSyncRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Sheet sync run not found")
    return await _run_detail(db, run)


async def _run_detail(db: AsyncSession, run: SheetSyncRun) -> SheetSyncRunDetailResponse:
    """The run's summary plus its first 20 rows; the rest come from /rows as the admin scrolls."""
    query = select(SheetSyncRow).where(SheetSyncRow.run_id == run.id).order_by(SheetSyncRow.row_number.asc(), SheetSyncRow.id)
    rows, next_offset, _ = await paginate(db, query, PageParams(offset=0, limit=MAX_PAGE), count=False)
    pending = await db.scalar(select(func.count(SheetSyncRow.id)).where(SheetSyncRow.run_id == run.id, SheetSyncRow.status == "pending_review")) or 0
    return SheetSyncRunDetailResponse(**sheet_sync_run_payload(run).model_dump(), rows=[sheet_sync_row_payload(row) for row in rows], rows_next_offset=next_offset, pending_rows=pending)


@router.get("/admin/sheet-sync/runs/{run_id}/rows", response_model=SheetSyncRowPage)
async def sheet_sync_run_rows(run_id: str, page: PageParams = Depends(), _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> SheetSyncRowPage:
    if not await db.get(SheetSyncRun, run_id):
        raise HTTPException(status_code=404, detail="Sheet sync run not found")
    query = select(SheetSyncRow).where(SheetSyncRow.run_id == run_id).order_by(SheetSyncRow.row_number.asc(), SheetSyncRow.id)
    rows, next_offset, total = await paginate(db, query, page)
    return SheetSyncRowPage(items=[sheet_sync_row_payload(row) for row in rows], next_offset=next_offset, total=total)


@router.post("/admin/sheet-sync/sync", response_model=SheetSyncRunDetailResponse, status_code=201)
async def sync_public_opportunity_sheet(user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> SheetSyncRunDetailResponse:
    settings = get_settings()
    if not settings.google_sheets_sync_enabled:
        raise HTTPException(status_code=409, detail="Google Sheet synchronisation is disabled")
    run = SheetSyncRun(
        spreadsheet_id=settings.google_sheets_spreadsheet_id,
        source_url=settings.google_sheets_source_url,
        sheet_name=settings.google_sheets_opportunities_tab,
        created_by=user.id,
    )
    db.add(run)
    await db.flush()
    try:
        content = await fetch_public_csv(settings)
        parsed_rows = parse_csv(content)
    except Exception as exc:
        run.status = "failed"
        run.error_message = str(exc)[:1000]
        run.completed_at = datetime.now(timezone.utc)
        await db.commit()
        logger.warning("sheet sync failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not synchronise the public opportunity sheet") from exc

    # The raw row snapshot is retained in the run record. When MongoDB is
    # configured, the same CSV can also be archived by the ingestion layer.
    raw_snapshot_ref = f"sheet://{run.id}/{settings.google_sheets_opportunities_tab}"
    if settings.mongodb_url:
        try:
            raw_snapshot_ref = await persist_raw_snapshot(public_csv_url(settings), content, "text/csv")
        except Exception as exc:  # noqa: BLE001 - keep admin preview usable while surfacing the warning
            run.error_message = f"Mongo raw snapshot unavailable: {exc}"[:1000]

    source = await db.scalar(select(IngestionSource).where(IngestionSource.source_url == settings.google_sheets_source_url))
    if not source:
        source = IngestionSource(name="Twual Opportunity Feed", source_url=settings.google_sheets_source_url, source_type="google_sheet")
        db.add(source)
        await db.flush()
    source.last_fetched_at = datetime.now(timezone.utc)

    seen_keys: set[str] = set()
    created_candidate_count = 0
    duplicate_count = 0
    for parsed in parsed_rows:
        row_status = "pending_review"
        row_warnings = list(parsed.warnings)
        candidate_id: str | None = None
        if parsed.errors:
            row_status = "rejected"
        elif parsed.dedupe_key in seen_keys:
            row_status = "duplicate"
            row_warnings.append("Duplicate key appears more than once in this sheet sync")
            duplicate_count += 1
        else:
            previous = await db.scalar(
                select(SheetSyncRow)
                .join(SheetSyncRun, SheetSyncRun.id == SheetSyncRow.run_id)
                .where(
                    SheetSyncRun.spreadsheet_id == settings.google_sheets_spreadsheet_id,
                    SheetSyncRow.dedupe_key == parsed.dedupe_key,
                )
                .order_by(SheetSyncRow.created_at.desc())
            )
            if previous and previous.content_hash == parsed.content_hash and previous.status in {"pending_review", "published", "rejected", "duplicate"}:
                row_status = "duplicate"
                row_warnings.append("Already imported with the same content hash")
                duplicate_count += 1
            else:
                fields = candidate_fields(parsed, raw_snapshot_ref)
                candidate = IngestionCandidate(
                    source_id=source.id,
                    source_url=fields["source_url"],
                    content_hash=parsed.content_hash,
                    title=fields["title"],
                    summary=fields["summary"],
                    category=fields["category"],
                    location=fields["location"],
                    application_url=fields["application_url"],
                    deadline=fields["deadline"],
                    benefits=fields["benefits"],
                    eligibility=fields["eligibility"],
                    extraction=fields["extraction"],
                    confidence=fields["confidence"],
                    raw_snapshot_ref=raw_snapshot_ref,
                )
                db.add(candidate)
                await db.flush()
                candidate_id = candidate.id
                created_candidate_count += 1
            seen_keys.add(parsed.dedupe_key)
        db.add(SheetSyncRow(
            run_id=run.id,
            row_number=parsed.row_number,
            sheet_record_id=parsed.normalized.get("record_id"),
            dedupe_key=parsed.dedupe_key,
            content_hash=parsed.content_hash,
            title=parsed.normalized.get("title", ""),
            provider=parsed.normalized.get("provider", ""),
            status=row_status,
            candidate_id=candidate_id,
            image_url=parsed.normalized.get("image_url"),
            raw_data=parsed.raw,
            normalized_data=parsed.normalized,
            validation_errors=parsed.errors,
            warnings=row_warnings,
        ))

    run.total_rows = len(parsed_rows)
    run.candidate_rows = created_candidate_count
    run.rejected_rows = sum(1 for row in parsed_rows if row.errors)
    run.warning_rows = sum(1 for row in parsed_rows if row.warnings)
    run.duplicate_rows = duplicate_count
    run.status = "completed"
    run.completed_at = datetime.now(timezone.utc)
    db.add(AuditLog(actor_id=user.id, action="sheet_sync.completed", entity_type="sheet_sync_run", entity_id=run.id, metadata_json={"rows": run.total_rows, "candidates": run.candidate_rows, "rejected": run.rejected_rows, "duplicates": run.duplicate_rows}))
    await db.commit()
    return await _run_detail(db, run)


@router.post("/admin/sheet-sync/rows/{row_id}/publish", response_model=OpportunityResponse)
async def publish_sheet_sync_row(row_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    row = await db.get(SheetSyncRow, row_id)
    if not row or not row.candidate_id:
        raise HTTPException(status_code=404, detail="Publishable sheet row not found")
    if row.status != "pending_review":
        raise HTTPException(status_code=409, detail=f"This row is already {row.status}")
    candidate = await db.get(IngestionCandidate, row.candidate_id)
    if not candidate or candidate.status != "pending_review":
        raise HTTPException(status_code=409, detail="This row no longer has a pending candidate")
    item = await publish_ingestion_candidate(candidate, user, db)
    row.status = "published"
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/admin/sheet-sync/rows/{row_id}/reject")
async def reject_sheet_sync_row(row_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    row = await db.get(SheetSyncRow, row_id)
    if not row:
        raise HTTPException(status_code=404, detail="Sheet row not found")
    if row.candidate_id:
        candidate = await db.get(IngestionCandidate, row.candidate_id)
        if candidate:
            candidate.status = "rejected"
    row.status = "rejected"
    db.add(AuditLog(actor_id=user.id, action="sheet_sync.row_rejected", entity_type="sheet_sync_row", entity_id=row.id))
    await db.commit()
    return {"status": "rejected", "row_id": row.id}


@router.post("/admin/sheet-sync/runs/{run_id}/publish-all")
async def publish_all_sheet_sync_rows(run_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, int | str]:
    run = await db.get(SheetSyncRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Sheet sync run not found")
    rows = list((await db.scalars(select(SheetSyncRow).where(SheetSyncRow.run_id == run_id, SheetSyncRow.status == "pending_review"))).all())
    published = 0
    rejected = 0
    duplicates = 0
    for row in rows:
        candidate = await db.get(IngestionCandidate, row.candidate_id) if row.candidate_id else None
        if not candidate or candidate.status != "pending_review":
            row.status = "rejected"
            rejected += 1
            continue
        try:
            await publish_ingestion_candidate(candidate, user, db)
            row.status = "published"
            published += 1
        except HTTPException as exc:
            if exc.status_code == 409:
                row.status = "duplicate"
                duplicates += 1
            else:
                row.status = "rejected"
                row.validation_errors = [*(row.validation_errors or []), str(exc.detail)]
                rejected += 1
    db.add(AuditLog(actor_id=user.id, action="sheet_sync.publish_all", entity_type="sheet_sync_run", entity_id=run.id, metadata_json={"published": published, "rejected": rejected, "duplicates": duplicates}))
    await db.commit()
    return {"status": "completed", "published": published, "rejected": rejected, "duplicates": duplicates}


@router.post("/admin/ingestion/candidates/{candidate_id}/approve", response_model=OpportunityResponse)
async def approve_candidate(candidate_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    candidate = await db.get(IngestionCandidate, candidate_id)
    if not candidate or candidate.status != "pending_review":
        raise HTTPException(status_code=404, detail="Pending ingestion candidate not found")
    item = await publish_ingestion_candidate(candidate, user, db)
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/admin/ingestion/candidates/{candidate_id}/reject")
async def reject_candidate(candidate_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    candidate = await db.get(IngestionCandidate, candidate_id)
    if not candidate:
        raise HTTPException(status_code=404, detail="Ingestion candidate not found")
    candidate.status = "rejected"
    db.add(AuditLog(actor_id=user.id, action="ingestion_candidate.rejected", entity_type="ingestion_candidate", entity_id=candidate.id))
    await db.commit()
    return {"status": "rejected", "candidate_id": candidate.id}


async def _review_target(db: AsyncSession, opportunity_id: str) -> tuple[Opportunity, Organisation | None]:
    item = await db.get(Opportunity, opportunity_id)
    if not item:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    org = await db.get(Organisation, item.organisation_id) if item.organisation_id else None
    return item, org


@router.post("/admin/opportunities/{opportunity_id}/approve", response_model=OpportunityResponse)
async def approve(opportunity_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    item, org = await _review_target(db, opportunity_id)
    if item.deadline and is_expired(item.deadline):
        raise HTTPException(status_code=422, detail="Expired opportunities cannot be published")
    if org and org.status in {"suspended", "rejected"}:
        raise HTTPException(status_code=403, detail="This organisation is suspended or was not approved")
    item.status = OpportunityStatus.PUBLISHED
    item.verification_label = VERIFIED_LABEL if org and org.verified else "Reviewed Source"
    item.published_at = item.published_at or datetime.now(timezone.utc)
    metadata = dict(item.fit_metadata or {})
    metadata["review"] = {"status": "approved", "reviewed_at": datetime.now(timezone.utc).isoformat()}
    item.fit_metadata = metadata
    db.add(AuditLog(actor_id=user.id, action="opportunity.approved", entity_type="opportunity", entity_id=item.id, metadata_json={"organisation_id": item.organisation_id}))
    if org:
        await email_owners(db, org, "opportunity_approved", {"title": item.title, "link": frontend_link(f"/o/{item.share_code}")})
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/admin/opportunities/{opportunity_id}/reject", response_model=OpportunityResponse)
async def reject_opportunity(opportunity_id: str, payload: ReasonRequest, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> OpportunityResponse:
    item, org = await _review_target(db, opportunity_id)
    item.status = OpportunityStatus.REJECTED
    metadata = dict(item.fit_metadata or {})
    metadata["review"] = {"status": "rejected", "reason": payload.reason, "reviewed_at": datetime.now(timezone.utc).isoformat()}
    item.fit_metadata = metadata
    db.add(AuditLog(actor_id=user.id, action="opportunity.rejected", entity_type="opportunity", entity_id=item.id, metadata_json={"organisation_id": item.organisation_id, "reason": payload.reason}))
    if org:
        await email_owners(db, org, "opportunity_rejected", {"title": item.title, "link": frontend_link("/partners/dashboard"), "reason": payload.reason})
    await db.commit()
    await db.refresh(item)
    return opportunity_payload(item)


@router.post("/admin/opportunities/{opportunity_id}/sponsored")
async def set_opportunity_sponsored(opportunity_id: str, payload: SponsoredUpdate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    item, _ = await _review_target(db, opportunity_id)
    item.sponsored = payload.sponsored
    db.add(AuditLog(actor_id=user.id, action="opportunity.sponsored" if payload.sponsored else "opportunity.unsponsored", entity_type="opportunity", entity_id=item.id, metadata_json={}))
    await db.commit()
    return {"id": item.id, "sponsored": item.sponsored}


async def _collection_or_404(db: AsyncSession, collection_id: str) -> Collection:
    collection = await db.get(Collection, collection_id)
    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")
    return collection


async def _admin_collection_payload(db: AsyncSession, collection: Collection) -> dict:
    items = await collection_opportunities(db, collection.id, public=False)  # capped at 200 in the query
    return collection_payload(collection, [full_item(item) for item in items])


async def _set_collection_items(db: AsyncSession, collection: Collection, opportunity_ids: list[str]) -> None:
    ordered = list(dict.fromkeys(opportunity_ids))
    if ordered:
        found = set((await db.scalars(select(Opportunity.id).where(Opportunity.id.in_(ordered)))).all())
        missing = [item for item in ordered if item not in found]
        if missing:
            raise HTTPException(status_code=422, detail=f"Unknown opportunity ids: {', '.join(missing[:5])}")
    existing = await db.scalars(select(CollectionItem).where(CollectionItem.collection_id == collection.id))
    for row in existing.all():
        await db.delete(row)
    await db.flush()
    for position, opportunity_id in enumerate(ordered):
        db.add(CollectionItem(collection_id=collection.id, opportunity_id=opportunity_id, position=position))


def _check_window(starts_at: datetime | None, ends_at: datetime | None) -> None:
    if starts_at and ends_at:
        start = starts_at if starts_at.tzinfo else starts_at.replace(tzinfo=timezone.utc)
        end = ends_at if ends_at.tzinfo else ends_at.replace(tzinfo=timezone.utc)
        if end <= start:
            raise HTTPException(status_code=422, detail="ends_at must be after starts_at")


@router.get("/admin/collections")
async def admin_collections(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    collections = (await db.scalars(select(Collection).order_by(Collection.created_at.desc()))).all()
    return [await _admin_collection_payload(db, item) for item in collections]


@router.post("/admin/collections", status_code=201)
async def admin_create_collection(payload: CollectionCreate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    _check_window(payload.starts_at, payload.ends_at)
    slug = payload.slug or slugify(payload.title)
    if await db.scalar(select(Collection.id).where(Collection.slug == slug)):
        if payload.slug:
            raise HTTPException(status_code=409, detail="A collection with this slug already exists")
        slug = f"{slug[:52]}-{secrets.token_hex(3)}"
    collection = Collection(slug=slug, title=payload.title, description=payload.description, kind=payload.kind, published=payload.published, starts_at=payload.starts_at, ends_at=payload.ends_at, created_by=user.id)
    db.add(collection)
    await db.flush()
    await _set_collection_items(db, collection, payload.opportunity_ids)
    db.add(AuditLog(actor_id=user.id, action="collection.created", entity_type="collection", entity_id=collection.id, metadata_json={"slug": slug}))
    await db.commit()
    return await _admin_collection_payload(db, collection)


@router.patch("/admin/collections/{collection_id}")
async def admin_update_collection(collection_id: str, payload: CollectionUpdate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    collection = await _collection_or_404(db, collection_id)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("slug") and changes["slug"] != collection.slug and await db.scalar(select(Collection.id).where(Collection.slug == changes["slug"])):
        raise HTTPException(status_code=409, detail="A collection with this slug already exists")
    _check_window(changes.get("starts_at", collection.starts_at), changes.get("ends_at", collection.ends_at))
    for field, value in changes.items():
        if field in {"slug", "title", "kind", "published"} and value is None:
            continue
        setattr(collection, field, value)
    db.add(AuditLog(actor_id=user.id, action="collection.updated", entity_type="collection", entity_id=collection.id, metadata_json={"fields": sorted(changes)}))
    await db.commit()
    await db.refresh(collection)
    return await _admin_collection_payload(db, collection)


@router.delete("/admin/collections/{collection_id}", status_code=204)
async def admin_delete_collection(collection_id: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> Response:
    collection = await _collection_or_404(db, collection_id)
    await _set_collection_items(db, collection, [])
    await db.delete(collection)
    db.add(AuditLog(actor_id=user.id, action="collection.deleted", entity_type="collection", entity_id=collection_id, metadata_json={"slug": collection.slug}))
    await db.commit()
    return Response(status_code=204)


@router.put("/admin/collections/{collection_id}/items")
async def admin_set_collection_items(collection_id: str, payload: CollectionItemsUpdate, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    collection = await _collection_or_404(db, collection_id)
    await _set_collection_items(db, collection, payload.opportunity_ids)
    db.add(AuditLog(actor_id=user.id, action="collection.items_set", entity_type="collection", entity_id=collection.id, metadata_json={"count": len(payload.opportunity_ids)}))
    await db.commit()
    return await _admin_collection_payload(db, collection)


@router.get("/admin/reports", response_model=list[TrustReportResponse])
async def trust_reports(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[TrustReportResponse]:
    result = await db.scalars(select(TrustReport).where(TrustReport.status == "open").order_by(TrustReport.created_at.asc()))
    return [TrustReportResponse.model_validate(item) for item in result.all()]


@router.post("/admin/reports/{report_id}/resolve", response_model=TrustReportResponse)
async def resolve_report(report_id: str, payload: dict[str, str], user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> TrustReportResponse:
    report = await db.get(TrustReport, report_id)
    if not report:
        raise HTTPException(status_code=404, detail="Trust report not found")
    resolution = payload.get("resolution", "reviewed")
    report.status = "resolved"
    report.resolution = resolution
    report.resolved_at = datetime.now(timezone.utc)
    if resolution in {"remove", "pause"}:
        opportunity = await db.get(Opportunity, report.opportunity_id)
        if opportunity:
            opportunity.status = OpportunityStatus.REJECTED if resolution == "remove" else OpportunityStatus.PAUSED
    db.add(AuditLog(actor_id=user.id, action="trust_report.resolved", entity_type="trust_report", entity_id=report.id, metadata_json={"resolution": resolution}))
    await db.commit()
    await db.refresh(report)
    return TrustReportResponse.model_validate(report)


@router.post("/admin/opportunities/expire")
async def expire_opportunities(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, int]:
    result = await db.scalars(select(Opportunity).where(Opportunity.status == OpportunityStatus.PUBLISHED))
    expired = 0
    for item in result.all():
        if item.deadline and is_expired(item.deadline):
            item.status = OpportunityStatus.EXPIRED
            expired += 1
    await db.commit()
    return {"expired": expired}


@router.get("/admin/audit")
async def audit_logs(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(100))
    return [
        {"id": item.id, "actor_id": item.actor_id, "action": item.action, "entity_type": item.entity_type, "entity_id": item.entity_id, "metadata": item.metadata_json, "created_at": item.created_at}
        for item in result.all()
    ]


@router.get("/admin/operations")
async def operations_status(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    service_health = await health()
    settings = get_settings()
    received = await db.scalar(select(PaymentEvent).order_by(PaymentEvent.created_at.desc()))
    processed = await db.scalar(select(PaymentEvent).where(PaymentEvent.processed.is_(True)).order_by(PaymentEvent.created_at.desc()))
    pending_payments = await db.scalar(select(func.count(BillingCheckoutSession.id)).where(BillingCheckoutSession.status == "pending")) or 0
    failed_payments = await db.scalar(select(func.count(BillingPayment.id)).where(BillingPayment.status == "failed")) or 0
    duplicate_events = await db.scalar(select(func.count(PaymentEvent.id)).where(PaymentEvent.provider_event_id.like("duplicate:%"))) or 0
    failed_webhooks = await db.scalar(select(func.count(PaymentEvent.id)).where(PaymentEvent.processed.is_(False))) or 0
    state_rows = await db.execute(select(Subscription.status, func.count(Subscription.id)).group_by(Subscription.status))
    return {
        "services": service_health,
        "backup": await backup_manifest_status(),
        "configuration": {
            "storage": uses_remote_storage(),
            "malware_scanning": bool(settings.clamav_host),
            "error_tracking": bool(settings.error_tracking_dsn),
            "metrics": settings.metrics_enabled,
            "rate_limiting": settings.rate_limit_enabled,
            "retention": {"email_delivery_days": settings.retention_email_delivery_days, "snapshot_days": settings.retention_snapshot_days},
        },
        "billing": {
            "configured": bool(settings.paystack_secret_key),
            "environment": "live" if settings.paystack_secret_key.startswith("sk_live") else "test" if settings.paystack_secret_key else "not_configured",
            "plan_code_configured": bool(configured_paystack_plan_code()),
            "webhook_url_configured": bool(settings.paystack_webhook_url),
            "last_received_webhook": received.created_at if received else None,
            "last_processed_webhook": processed.created_at if processed else None,
            "failed_webhook_count": failed_webhooks,
            "duplicate_event_count": duplicate_events,
            "pending_payment_count": pending_payments,
            "failed_payment_count": failed_payments,
            "subscription_states": {status: count for status, count in state_rows.all()},
            "checkout_order": checkout_providers(),
            "providers": [await _provider_health(db, name) for name in PAYMENT_PROVIDER_NAMES],
        },
    }


async def _provider_health(db: AsyncSession, name: str) -> dict:
    """One provider's configuration, circuit state and webhook activity. No secrets."""
    settings = get_settings()
    if name == "paystack":
        plans = {"month_ngn": bool(configured_paystack_plan_code()), "year_ngn": bool(settings.paystack_pro_yearly_plan_code), "month_usd": bool(settings.paystack_pro_usd_plan_code), "year_usd": bool(settings.paystack_pro_usd_yearly_plan_code)}
        webhook_secret = bool(settings.paystack_secret_key)
    else:
        plans = {"month_ngn": bool(settings.flutterwave_pro_plan_id), "year_ngn": bool(settings.flutterwave_pro_yearly_plan_id), "month_usd": bool(settings.flutterwave_pro_usd_plan_id), "year_usd": bool(settings.flutterwave_pro_usd_yearly_plan_id)}
        webhook_secret = bool(settings.flutterwave_secret_hash)
    last = await db.scalar(select(PaymentEvent.created_at).where(PaymentEvent.provider == name).order_by(PaymentEvent.created_at.desc()).limit(1))
    unprocessed = await db.scalar(select(func.count(PaymentEvent.id)).where(PaymentEvent.provider == name, PaymentEvent.processed.is_(False))) or 0
    active = await db.scalar(select(func.count(Subscription.id)).where(Subscription.provider == name, Subscription.status.in_(["active", "non_renewing"]))) or 0
    return {
        "name": name,
        "label": payment_label(name),
        "configured": provider_configured(name),
        "takes_checkouts": name in checkout_providers() and provider_configured(name),
        "environment": payment_environment(name),
        "plans": plans,
        "webhook_secret_configured": webhook_secret,
        "last_webhook_at": last,
        "unprocessed_webhooks": unprocessed,
        "active_subscriptions": active,
        **breaker.snapshot(name),
    }


@router.get("/admin/billing/health", response_model=BillingAdminHealthResponse)
async def billing_admin_health(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> BillingAdminHealthResponse:
    payload = (await operations_status(_, db)).get("billing", {})
    return BillingAdminHealthResponse(**payload)


@router.get("/admin/billing/events")
async def billing_admin_events(reference: str | None = Query(default=None), _: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    query = select(PaymentEvent).order_by(PaymentEvent.created_at.desc()).limit(100)
    if reference:
        query = query.where(PaymentEvent.payload["data"]["reference"].as_string() == reference)
    events = await db.scalars(query)
    return [{"id": event.id, "provider_event_id": event.provider_event_id, "event_type": event.event_type, "processed": event.processed, "created_at": event.created_at} for event in events.all()]


@router.post("/admin/site-metrics/refresh")
async def admin_refresh_site_metrics(user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Re-read the landing rotator lines from the Google Sheet now (after editing the sheet)."""
    from ..site_metrics import refresh_site_metrics, stored_lines

    lines = await refresh_site_metrics(db)
    if not lines:
        raise HTTPException(status_code=502, detail="Could not read the Website Metrics sheet. The previous lines are still showing.")
    _, fetched_at = await stored_lines(db)
    db.add(AuditLog(actor_id=user.id, action="site_metrics.refresh", entity_type="site_metrics", entity_id="lines", metadata_json={"lines": len(lines)}))
    await db.commit()
    return {"lines": lines, "fetched_at": fetched_at}


@router.post("/admin/billing/plans/check")
async def billing_admin_check_plans(user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Ask Paystack and Flutterwave for every configured plan and compare it with Twual's prices."""
    rows = await check_plans(db)
    ok = all(row["ok"] for row in rows)
    db.add(AuditLog(actor_id=user.id, action="billing.plans_check", entity_type="billing", entity_id="plans", metadata_json={"ok": ok, "problems": sum(len(row["problems"]) for row in rows)}))
    await db.commit()
    return {"ok": ok, "plans": rows}


@router.post("/admin/billing/reconcile/{reference}")
async def billing_admin_reconcile(reference: str, user: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict[str, str | bool | None]:
    checkout = await db.scalar(select(BillingCheckoutSession).where(BillingCheckoutSession.reference == reference))
    if not checkout:
        raise HTTPException(status_code=404, detail="Checkout reference not found")
    provider = checkout.provider or "paystack"
    try:
        event_name, data, provider_status, transaction_id = await verify_reference(provider, reference)
    except ReferenceMismatch as exc:
        raise HTTPException(status_code=502, detail=f"{payment_label(provider)} returned a different transaction") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"{payment_label(provider)} verification is temporarily unavailable") from exc
    outcome = "pending"
    if event_name:
        prefix = "admin-verification" if provider == "paystack" else f"admin-verification:{provider}"
        provider_id = f"{prefix}:{reference}:{transaction_id or 'unknown'}:{provider_status}"
        event = await db.scalar(select(PaymentEvent).where(PaymentEvent.provider_event_id == provider_id))
        if not event:
            event = PaymentEvent(provider=provider, provider_event_id=provider_id, event_type=event_name, payload={"event": event_name, "data": data}, processed=True)
            db.add(event)
            outcome = await apply_provider_event(db, event_name, event.payload, provider=provider)
        else:
            outcome = "duplicate"
    db.add(AuditLog(actor_id=user.id, action="billing.reconcile", entity_type="billing_checkout_session", entity_id=checkout.id, metadata_json={"reference": reference, "provider": provider, "provider_status": provider_status, "outcome": outcome}))
    await db.commit()
    return {"reference": reference, "provider_status": provider_status, "processed": event_name is not None, "outcome": outcome}


@router.get("/admin/analytics/overview")
async def analytics_overview(_: User = Depends(admin_user), db: AsyncSession = Depends(get_db)) -> dict:
    status_rows = await db.execute(select(Opportunity.status, func.count(Opportunity.id)).group_by(Opportunity.status))
    event_rows = await db.execute(select(OpportunityEvent.event_type, func.count(OpportunityEvent.id)).group_by(OpportunityEvent.event_type))
    counts = {
        "users": await db.scalar(select(func.count(User.id))) or 0,
        "organisations": await db.scalar(select(func.count(Organisation.id))) or 0,
        "open_reports": await db.scalar(select(func.count(TrustReport.id)).where(TrustReport.status == "open")) or 0,
        "pending_candidates": await db.scalar(select(func.count(IngestionCandidate.id)).where(IngestionCandidate.status == "pending_review")) or 0,
    }
    return {"counts": counts, "opportunities_by_status": {status: count for status, count in status_rows.all()}, "events_by_type": {event_type: count for event_type, count in event_rows.all()}}
