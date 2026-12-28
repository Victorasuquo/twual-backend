# Twual Technical PRD

## System boundary

The API is a modular FastAPI monolith. Postgres owns transactional state. MongoDB stores ingestion material. Redis and Celery execute asynchronous work. Object storage stores private documents and media.

## Non-negotiable invariants

1. Only human-approved opportunities can be published.
2. Hard eligibility gates run before ranking.
3. AI-extracted facts remain unconfirmed until reviewed by the Runner.
4. Source and organisation permissions are tenant-scoped.
5. Payment webhooks are authenticated and idempotent.
6. CVs and evidence files are private and accessed through short-lived signed URLs.
7. All moderation and publication actions are auditable.

## Delivery contract

The API exposes versioned `/api/v1` routes for auth, Runner profiles, The Line, Locks, Sources, Admin review, and billing. The existing React frontend can integrate through the OpenAPI schema without sharing database concerns.

## Production readiness

Before public launch, add real OIDC credentials, Paystack webhook signing, Resend domain verification, object storage, malware scanning, migrations, backups, observability, load tests, data-retention controls, and a Nigerian data-protection review.
