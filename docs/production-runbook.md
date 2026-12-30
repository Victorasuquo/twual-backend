# Twual production runbook

Phase 4 is not complete until staging and production have passed this runbook with real credentials.

## Release prerequisites

Configure these in the deployment secret store, never in GitHub source files or a checked-in `.env`:

- `DATABASE_URL`: Supabase PostgreSQL pooler URL with TLS enabled.
- `MONGODB_URL` and `MONGODB_DATABASE`: MongoDB Atlas cluster and database.
- `REDIS_URL`: managed Redis with TLS where supported.
- `STORAGE_BUCKET`, `STORAGE_REGION`, `STORAGE_ACCESS_KEY`, `STORAGE_SECRET_KEY`, and optional `STORAGE_ENDPOINT_URL` for private S3-compatible object storage.
- `JWT_SECRET`: random secret, at least 32 characters, rotated through a controlled deployment.
- `RESEND_API_KEY` and a verified `RESEND_FROM_EMAIL` domain.
- `PAYSTACK_SECRET_KEY`, the `PAYSTACK_PRO_*_PLAN_CODE` settings, and the Paystack webhook URL.
- Optional backup provider: `FLUTTERWAVE_SECRET_KEY`, `FLUTTERWAVE_SECRET_HASH`, the `FLUTTERWAVE_PRO_*_PLAN_ID` settings, and `PAYMENT_PROVIDERS` (checkout order).
- Google OIDC credentials and the exact production callback URL when Google sign-in is enabled.
- `CLAMAV_HOST` and `CLAMAV_PORT` for the malware scanner, with `MALWARE_SCANNING_REQUIRED=true`.
- `ERROR_TRACKING_DSN` and `METRICS_ENABLED=true` for operational visibility.

The API refuses to boot in `APP_ENV=production` when required remote services or secrets are missing. This is intentional: a production process must not silently use SQLite, local uploads, or an unavailable queue.

## Database release

Run migrations as a one-off release task before starting new API workers:

```bash
alembic upgrade head
```

Review the migration plan and take a managed Postgres backup before applying it. Roll back only through a reviewed migration and release rollback:

```bash
alembic downgrade -1
```

Do not call `Base.metadata.create_all` against a production database. The API only uses that development path when `APP_ENV=development`.

## Deploy and verify

1. Build the immutable image in CI and deploy API, Celery worker, and Celery beat from the same image digest.
2. Run the migration release task.
3. Confirm `GET /api/v1/health/live` returns 200.
4. Confirm `GET /api/v1/health/ready` reports Postgres, Mongo, and Redis as `ok`.
5. Exercise registration, email verification, profile update, feed, Lock, Source submission, admin approval, Resend delivery, and Paystack webhook replay in staging.
6. Confirm object uploads land in a private bucket and only signed URLs are used for access.
7. Confirm logs contain `X-Request-ID` and no access tokens, CV contents, or provider secrets.
8. Confirm `/api/v1/metrics` is scraped by the monitoring system and `/api/v1/admin/operations` reports healthy dependencies for an admin session.

## Backups and restore drill

- Enable Supabase scheduled backups/PITR and MongoDB Atlas continuous backups before launch.
- Keep object storage versioning and a lifecycle policy that matches the retention policy.
- After every managed backup run, publish a small JSON manifest at `BACKUP_MANIFEST_KEY` containing `run_id` and an ISO-8601 `completed_at`; the operations dashboard will flag missing or stale manifests. The repository includes `python scripts/publish_backup_manifest.py` for that callback.
- At least quarterly, restore Postgres, MongoDB, and a sample object prefix into an isolated staging project.
- Run migrations, health checks, and the smoke-test suite against the restored stack.
- Record the restore time, data loss window, failed checks, and remediation owner in the release log.

## Incident response

- **A payment provider is down.** Nothing to do for checkout: it fails over to the next provider in `PAYMENT_PROVIDERS` and the circuit breaker keeps it there for the cooldown (admin → Operations → Payments shows each provider's failures and last error). Renewals on the provider that is down are delayed, not lost: Runners keep Pro for 24 hours past the period end, and webhook events that could not be verified stay unprocessed and are retried every 10 minutes. For a long outage, put the healthy provider first in `PAYMENT_PROVIDERS` and redeploy. Keep the other provider's keys so its subscribers keep renewing once it is back.

- For unsafe or payment-demand content, pause the opportunity, preserve the audit record, and resolve the Trustcore case.
- For credential exposure, revoke/rotate the affected secret, invalidate sessions if JWT signing material was exposed, and review logs.
- For queue or database degradation, stop new releases, keep the API in a safe degraded state, and replay dead-letter work only after root cause review.
- Roll back the image first; roll back a migration only when the migration is explicitly reversible and the data impact is understood.

## Phase 4 sign-off

The release owner must attach CI results, staging smoke-test evidence, backup restore evidence, security review, and data-protection/DPO approval before changing the roadmap status to DONE.
