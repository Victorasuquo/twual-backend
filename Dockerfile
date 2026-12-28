# One image runs every role: api, worker, beat and the per-release migrate task.
# Build:  docker build -t twual-api .
# Run:    docker run --env-file .env twual-api api|worker|beat|migrate
FROM python:3.12-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY pyproject.toml requirements.lock* ./
COPY app ./app
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && if [ -f requirements.lock ]; then \
      /opt/venv/bin/pip install --require-hashes -r requirements.lock && /opt/venv/bin/pip install --no-deps . ; \
    else /opt/venv/bin/pip install . ; fi

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:$PATH" \
    PORT=8000 WEB_CONCURRENCY=2 FORWARDED_ALLOW_IPS="*"
RUN groupadd --system twual && useradd --system --gid twual --home /app --shell /usr/sbin/nologin twual
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY --chown=twual:twual app ./app
COPY --chown=twual:twual migrations ./migrations
COPY --chown=twual:twual alembic.ini ./alembic.ini
COPY --chown=twual:twual scripts ./scripts
RUN chmod +x scripts/entrypoint.sh && mkdir -p /app/uploads /tmp/celery && chown -R twual:twual /app/uploads /tmp/celery
USER twual
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/api/v1/health/live', timeout=3)" || exit 1
ENTRYPOINT ["scripts/entrypoint.sh"]
CMD ["api"]
