# Production image for RisingWaters.
#
#   docker build -f deploy/Dockerfile -t risingwaters:latest .
#   docker run --rm -p 8000:8000 --env-file .env risingwaters:latest
#
# The container runs as a non-root user, serves through gunicorn (see
# deploy/gunicorn.conf.py) and exposes /healthz (liveness) and /readyz (readiness) so a
# platform health check can tell "process up" from "can actually answer".
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_ENV=production \
    PORT=8000

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .

# SQLite lives in data/; give the runtime user write access without running as root.
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# Liveness only: /readyz would flap the container while a dependency is briefly down.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

CMD ["gunicorn", "-c", "deploy/gunicorn.conf.py", "app:app"]
