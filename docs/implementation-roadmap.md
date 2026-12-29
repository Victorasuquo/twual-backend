# Twual Implementation Roadmap

This document is the execution tracker for the Twual backend. A phase is marked **DONE** only after its implementation, automated checks, runtime verification, and acceptance criteria pass.

## Status legend

- **NOT STARTED** — work has not begun
- **IN PROGRESS** — implementation is actively being built
- **BLOCKED** — requires an external credential, product decision, or infrastructure dependency
- **DONE** — implementation and phase gate have passed

## Phase 0 — Product and platform foundation

Status: **DONE**

Delivered:

- Product Requirements Memo
- Technical PRD
- Domain and vocabulary baseline
- FastAPI project structure
- Environment configuration
- Docker Compose for API, Postgres, MongoDB, Redis, worker, and scheduler
- SQLAlchemy data model foundation
- JWT security foundation
- API versioning under `/api/v1`
- CI-ready lint and test commands

Phase gate passed:

- Python compilation passes
- Ruff passes
- Automated tests pass
- Local FastAPI runtime starts successfully
- Health endpoint responds successfully

## Phase 1 — Runner discovery loop

Status: **DONE**

Objective: make the core Runner journey usable from account creation to discovering and saving a relevant opportunity.

Implementation checklist:

- [x] Email/password registration
- [x] Email/password login
- [x] JWT access-token validation
- [x] Runner profile model
- [x] Profile update endpoint
- [x] Opportunity model
- [x] Published opportunity listing
- [x] Basic deterministic Fit Score
- [x] Personalised Line endpoint
- [x] Lock endpoint
- [x] Refresh-token session flow
- [x] Email verification and password reset boundaries
- [x] CV upload with development private-storage boundary
- [x] Asynchronous CV parsing boundary
- [x] Runner review state for extracted CV facts
- [x] Guided manual onboarding flow
- [x] Locker listing and removal
- [x] Move/Landing tracking
- [x] Dismiss/not-relevant feedback
- [x] Opportunity detail and recommendation-reason payloads
- [x] Frontend API client integration contract

Phase 1 acceptance gate: **PASSED**

- A new Runner can register, log in, complete a profile, and receive The Line.
- The Line contains only published and non-expired opportunities.
- Fit Score factors are returned and explainable.
- A Runner can Lock and view saved opportunities.
- CV parsing never changes confirmed profile facts without Runner confirmation.
- Authentication, profile, feed, and Lock flows have API integration tests.
- React frontend has a typed API client for authentication, profile, Line, Locker, Locks, and Moves.

Verification evidence:

- `python -m compileall app` passed.
- Ruff passed for backend and tests.
- Pytest passed for service and API integration tests.
- Runtime smoke test passed for registration, verification, refresh, profile update, CV upload, CV parse review state, Locker, and Trail.

Completed: 2026-09-20

## Phase 2 — AI sourcing and Trustcore

Status: **DONE**

Objective: create a reliable supply of current opportunities while preserving human approval and provenance.

Implementation checklist:

- [x] Connector interface for official websites, RSS, APIs, and manual imports
- [x] Daily Celery ingestion schedule
- [x] MongoDB source snapshot adapter with fail-closed provenance guarantees
- [x] Content hashing and duplicate detection
- [x] Provider-agnostic extraction boundary with deterministic local fallback
- [x] Structured extraction schema and confidence scoring
- [x] Taxonomy normalisation
- [x] Eligibility-rule extraction boundary
- [x] Source URL and evidence capture
- [x] SSRF-safe source fetching and link reachability boundary
- [x] Deadline validation and expiry jobs
- [x] Admin ingestion review queue
- [x] Approve, reject, duplicate, and publish actions
- [x] Trustcore labels and public provenance
- [x] Scam, payment-demand, broken-link, and incorrect-deadline reports
- [x] Immutable moderation audit trail

Phase 2 acceptance gate: **PASSED**

- Extraction can create candidates but cannot publish them.
- Every published opportunity has human approval, provenance, and expiry state.
- Duplicate and expired opportunities are prevented from reaching The Line.
- Admins can resolve reports and trace every moderation decision.
- An official-source connector runs successfully in the local/staging runtime.
- Ingestion, extraction, moderation, and expiry jobs have failure visibility and isolated connector failures.

Verification evidence:

- `python -m compileall app` passed.
- Ruff passed for backend and tests.
- Pytest passed with five tests, including extraction and private-address rejection.
- Runtime Trustcore smoke test passed: source creation, source fetch, candidate creation, provenance reference, human approval, public publication, Runner report, Admin resolution, and feed removal.
- Celery worker implements daily ingestion and expiry sweeps.

Completed: 2026-09-21

## Phase 3 — Source organisations and monetisation

Status: **DONE**

Objective: allow verified organisations to submit opportunities and support sustainable Twual revenue without pay-to-access ranking.

Implementation checklist:

- [x] Source onboarding form
- [x] Work-email/domain verification boundary
- [x] Organisation evidence submission
- [x] Source member invitations, acceptance, roles, and tenant permissions
- [x] Source verification cases
- [x] Listed, Verified, and Partner tier support
- [x] Source opportunity composer with drafts
- [x] First-post manual review and post-three-clean-post policy
- [x] Source dashboard analytics
- [x] Reach, qualified engagement, clicks, Locks, Moves, and Landings analytics
- [x] Paystack checkout boundary
- [x] Paystack webhook signature validation
- [x] Idempotent payment event processing
- [x] Subscription and entitlement records
- [x] Twual Plus entitlement foundation
- [x] Resend email provider adapter and delivery logging
- [x] Organisation invitation and email preference templates/boundaries
- [x] Twual Open sponsored-seat creation and allocation

Phase 3 acceptance gate: **PASSED**

- An organisation can submit evidence and remain pending until reviewed.
- A verified Source can submit an opportunity into the moderation queue.
- Source permissions cannot access another organisation’s data.
- Paystack events are signature-verified and safe to replay.
- Twual Plus unlocks product tools but never overrides eligibility or feed relevance.
- Resend messages are logged and preference-aware.

Verification evidence:

- `python -m compileall app` passed.
- Ruff passed for backend and tests.
- Pytest passed with seven tests.
- Runtime Source smoke test passed: onboarding, verification, draft creation, submission, Admin approval, publication, event analytics, and tenant-scoped dashboard access.
- Paystack webhook replay smoke test passed: the same signed event was accepted twice without duplicate processing.

Completed: 2026-09-23

## Phase 4 — Production hardening and launch

Status: **IN PROGRESS**

Objective: move from a working staging system to a safe, observable production release.

Implementation checklist:

- [ ] Managed Postgres deployment and staging connection
- [ ] MongoDB Atlas deployment and staging connection
- [ ] Redis deployment and staging connection
- [x] Private object-storage abstraction and signed URLs
- [x] Container deployment artifact and CI image build
- [x] Secrets management contract and production fail-fast validation
- [x] Database migrations and rollback procedure
- [ ] Automated managed backups and backup-manifest publisher
- [ ] Restore drill
- [x] Structured request logs and request IDs
- [x] Error tracking and Prometheus-compatible metrics adapters
- [x] Redis-backed rate limiting and production fail-closed behavior
- [x] Malware scanning adapter for CV and media uploads
- [x] SSRF-safe source fetching
- [ ] OWASP ASVS security review (internal pre-launch review done 2026-12-29; external review still required)
- [x] Data export and personal-data redaction workflow
- [x] Retention policy enforcement job
- [ ] Load and failure testing
- [x] Production runbook
- [ ] Data-protection/DPO review

Phase 4 implementation evidence so far:

- `app/config.py` refuses unsafe production configuration and remote-service omissions.
- `app/storage.py` supports private S3-compatible storage with local development fallback only.
- `app/redis_client.py` and `app/middleware.py` provide readiness checks, request IDs, security headers, structured logs, and rate limiting.
- `migrations/` contains the initial Alembic schema and `alembic upgrade head` was verified against a fresh database.
- `.github/workflows/ci.yml`, `docs/production-runbook.md`, and `docs/security-checklist.md` provide reproducible checks and release controls.
- Account export/redaction and storage-key validation have automated tests.
- `app/malware.py`, `app/retention.py`, `app/observability.py`, and `app/backups.py` provide the remaining operational adapters; `scripts/publish_backup_manifest.py` connects managed backup callbacks to the operations status view.

Launch build (2026-12-29), branch `launch` in both repos:

- Features: Google sign-in, direct signup with consent, Resend notifications (verify, reset, invites, org/opportunity decisions, deadline + application reminders, weekly digest, quota reset) with preferences and one-click unsubscribe; 5/day free quota and Twual Pro (₦999/mo); organisation portal (self-serve or admin invite, logo/banner, profile, evidence, team, analytics with unique viewers), public org profiles, verification inheritance and suspend kill-switch; Reels (YouTube IFrame player with autoplay on swipe, Instagram as link) with watch sessions, heartbeats and admin "Live now"; share links that open one item logged out, with OG previews; collections and weekly top picks; canonical taxonomy, fit scoring and CV parsing; hero rotator from the Google Sheet; PWA; AWS container deployment (`docs/deploy-aws.md`).
- Hardening: typed JWTs, single-use refresh with reuse revocation, `token_version`, auth rate limits behind the ALB, SSRF-safe fetch, Supabase pooler settings, Celery NullPool engine, billing exploit fixes and webhook reprocessing, production fail-fast for every remote service.
- Evidence: compile + ruff clean; pytest 244 passed, 0 skipped; `alembic upgrade head` + `alembic check` clean on SQLite and Postgres 16 (drift migration `f2a3b4c5d6e7`), downgrade/upgrade round-trip; `docker build` OK; 43-step HTTP smoke test against Postgres + Redis passed; internal security review (1 High quota bypass via share codes, 2 Medium, 3 Low) fixed with regression tests and the reviewer's proof-of-concept re-run; all 9 beat jobs executed once; headless-Chrome tour of 15 routes at 390px and 1366px (no console errors, no overflow), signup → onboarding → quota → Lock → Locker, rotator count-up/pause/reduced-motion, PWA manifest + service worker; frontend typecheck + build.

Phase 4 acceptance gate:

**NOT YET PASSED** — code-level hardening is in place, but a staging deployment with real Supabase, MongoDB Atlas, managed Redis, Resend, Paystack, object storage, backups, alerting, and security/privacy sign-off is still required.

## Execution rule

Work proceeds in order:

1. Complete all unchecked items in the active phase.
2. Run that phase’s acceptance gate.
3. Mark the phase **DONE** with the completion date and verification evidence.
4. Start the next phase only after the previous phase is complete.

Current active phase: **Phase 4 — Production hardening and launch**

## Phase 5 — Post-launch activation, intelligence, and scale

Status: **IN PROGRESS**

Phase 5 is being implemented as a follow-on product layer while Phase 4’s external deployment gate is completed. It turns the API foundation into an actual Runner workspace and gives Twual measurable, explainable engagement loops.

Implementation checklist:

- [x] Searchable and filterable Line endpoint
- [x] Offset/limit pagination contract for initial feed clients
- [x] Feedback-aware suppression of dismissed or not-relevant opportunities
- [x] In-app notification model and Runner notification center
- [x] Deadline reminder worker with idempotent deduplication
- [x] Admin product analytics overview
- [x] Typed frontend client for Runner and operations surfaces
- [x] Authenticated frontend Runner workspace at `/app`
- [x] Notifications and Move trail UI
- [x] Versioned database migration for Phase 5 tables
- [ ] Staging load test for paginated Line and notification workers
- [ ] Ranking experiment framework and outcome evaluation
- [ ] Production push/email digest activation after notification preference review

Phase 5 acceptance gate:

**NOT YET PASSED** — the product loop is implemented and locally verified, but staging performance, ranking evaluation, and production notification activation still require real deployment data and operational review.

Verification evidence so far:

- Backend tests, compilation, and Ruff checks pass.
- Alembic upgrades the notification migration to the current head.
- Frontend TypeScript and Vite production build pass.
- `/app` uses real login, Line, search, Lock, notification, and Move APIs; it does not use fabricated feed data.

Application tracker (Locker + Trail as one view), DONE:

- `GET /tracker` (Locked or Moved items with urgency, days left and a stage summary), `PATCH /trail/{opportunity_id}` (status, notes, reminder, checklist), checklist seeding from required documents/steps, and an hourly `send_tracker_reminders` beat job. Migration `a7c1e2d3f4b5`.
- Evidence: `tests/test_tracker.py`, full suite, Ruff and compile pass; Alembic upgrade/downgrade/upgrade and `alembic check` are clean on SQLite; headless Chrome at 390px and 1366px exercised Lock, stage change, checklist, reminder, notes and board/list with no console errors.

Current active phase: **Phase 5 — Post-launch activation, intelligence, and scale**
