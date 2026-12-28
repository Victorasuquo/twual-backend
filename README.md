# Twual Backend

FastAPI backend for Twual's Runner, Source, Trustcore, opportunity ingestion, and billing flows.

## Run locally

```bash
cp .env.example .env
docker compose up --build
```

API docs: `http://localhost:8000/docs`  
Health: `GET http://localhost:8000/api/v1/health`

Implementation is tracked phase by phase in [docs/implementation-roadmap.md](docs/implementation-roadmap.md). Phases 0–3 are complete; Phase 4’s external launch gate remains open while Phase 5 activation work is being implemented.

Postgres is authoritative. MongoDB is reserved for raw source snapshots and AI extraction artifacts; Redis/Celery handle asynchronous work. Provider credentials belong in environment variables, never in source control.

Staging and production use remote database URLs: Supabase PostgreSQL through `DATABASE_URL` and MongoDB Atlas through `MONGODB_URL`. See [docs/remote-infrastructure.md](docs/remote-infrastructure.md).

## Development checks

```bash
python -m compileall app
ruff check app
pytest
```

## Database migrations

Development creates the local SQLite schema automatically. Staging and production
must use the reviewed Alembic release step:

```bash
alembic upgrade head
alembic downgrade -1  # only after a reviewed rollback decision
```

Production startup validates Supabase/Postgres, MongoDB Atlas, managed Redis,
private object storage, Resend, Paystack, and JWT configuration before serving
traffic. See [docs/production-runbook.md](docs/production-runbook.md) for the
release, backup, restore, and incident procedures.

Operational endpoints:

- `GET /api/v1/health/live` — process liveness.
- `GET /api/v1/health/ready` — dependency readiness.
- `GET /api/v1/metrics` — Prometheus metrics when enabled.
- `GET /api/v1/admin/operations` — authenticated admin operations dashboard payload.
