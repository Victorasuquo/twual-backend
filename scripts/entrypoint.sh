#!/bin/sh
# Container entrypoint. The first argument picks the role.
set -eu
role="${1:-api}"
case "$role" in
  api)
    # FORWARDED_ALLOW_IPS should be the ALB/VPC CIDR (e.g. 10.0.0.0/16); "*" is acceptable only when the
    # task is reachable solely through the load balancer (security group restricted).
    exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" \
      --workers "${WEB_CONCURRENCY:-2}" --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}" \
      --no-server-header --timeout-graceful-shutdown 20
    ;;
  worker)
    exec celery -A app.worker.celery_app worker --loglevel="${LOG_LEVEL:-info}" \
      --concurrency "${CELERY_CONCURRENCY:-2}" --max-tasks-per-child 200
    ;;
  beat)
    # Run exactly ONE beat task. The schedule file is ephemeral; crontab schedules don't depend on it.
    exec celery -A app.worker.celery_app beat --loglevel="${LOG_LEVEL:-info}" --schedule /tmp/celery/celerybeat-schedule
    ;;
  migrate)
    exec alembic upgrade head
    ;;
  create-admin)
    shift
    exec python scripts/create_admin.py "$@"
    ;;
  seed-reels)
    shift
    exec python scripts/seed_reels.py "$@"
    ;;
  *)
    exec "$@"
    ;;
esac
