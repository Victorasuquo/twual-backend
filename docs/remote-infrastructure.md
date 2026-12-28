# Remote infrastructure configuration

Twual uses managed database URLs in staging and production.

## Supabase PostgreSQL

Set `DATABASE_URL` to the Supabase connection string. The API accepts `postgres://`, `postgresql://`, and `postgresql+asyncpg://` formats and normalises them for SQLAlchemy.

Use the Supabase pooler URL for container deployments. Keep `sslmode=require` in the URL; the API converts it to the asyncpg SSL connection option.

## MongoDB Atlas

Set `MONGODB_URL` to the MongoDB Atlas SRV connection string and `MONGODB_DATABASE` to the ingestion database name. The API creates one managed client with bounded pool sizes and a server-selection timeout.

Raw source snapshots are written to MongoDB before an ingestion candidate is committed to Postgres. If MongoDB is configured but unreachable, the ingestion request fails and no candidate is created. This prevents publishing an opportunity without its provenance snapshot.

## Production startup

Set:

```env
APP_ENV=production
REQUIRE_REMOTE_DATABASES=true
DATABASE_URL=postgresql://...
MONGODB_URL=mongodb+srv://...
REDIS_URL=redis://...
```

Production startup verifies that Postgres, MongoDB, and Redis are reachable. It also requires private object-storage credentials, Resend, Paystack, and a non-development JWT secret. Readiness is exposed at `/api/v1/health/ready`; liveness is exposed at `/api/v1/health/live`.

## Redis and private object storage

`REDIS_URL` is used by Celery and the request rate limiter. Use a managed Redis endpoint for staging and production; the API fails closed for rate-limited requests if Redis is unavailable in production.

Set `STORAGE_BUCKET`, `STORAGE_REGION`, `STORAGE_ACCESS_KEY`, and `STORAGE_SECRET_KEY` for an S3-compatible private bucket. `STORAGE_ENDPOINT_URL` is used for providers such as Cloudflare R2. CVs and opportunity media are written through the storage adapter and are never public by default.

Run `alembic upgrade head` as a release task before starting the API. Do not use `create_all` against a remote database.

Do not place connection strings in GitHub, Dockerfiles, frontend variables, or committed `.env` files. Use the deployment platform’s secret manager.
