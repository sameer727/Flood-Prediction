# Deploying RisingWaters

The app is a single Flask process with a model loaded at startup. Anything that can
run a Python WSGI app will do; the steps below cover the common path.

## 1. Choose the database

- **SQLite** (default): zero setup, fine for one instance and modest traffic.
- **PostgreSQL**: set `DATABASE_URL=postgresql://...` and install `psycopg[binary]`
  (already in `requirements.txt`). Do this before you have more than one web worker
  writing, and always before more than one instance.

## 2. Set the environment

Copy `.env.example`, fill it in, and make sure these are set:

| variable | why |
|---|---|
| `SECRET_KEY` | sessions break (or leak) without a real one |
| `SESSION_COOKIE_SECURE=1` | cookies only over HTTPS |
| `HSTS=1` | tells browsers to stay on HTTPS |
| `TRUST_PROXY=1` | only when you sit behind nginx/Cloudflare, so rate limits see real client IPs |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | seeds the first administrator |

## 3. Run it

    pip install -r requirements.txt
    gunicorn -c deploy/gunicorn.conf.py app:app

On Windows use `waitress-serve --port 5001 app:app` (gunicorn does not run there).

## 4. Reverse proxy (nginx example)

    server {
        listen 443 ssl http2;
        server_name your-domain.example;
        client_max_body_size 1m;

        location / {
            proxy_pass http://127.0.0.1:5001;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_read_timeout 120s;
        }
    }

`client_max_body_size 1m` matches the app's own `MAX_CONTENT_LENGTH`.

## 5. Monitor

- `GET /healthz` - liveness, no auth, no database. Point uptime monitoring here.
- `GET /api/data-status` - freshness of every external feed (signed-in users).
  A feed that has gone stale shows up here instead of failing silently.

## 6. Keep the data fresh

`.github/workflows/nightly-data.yml` collects new station-days nightly, rebuilds the
derived artefacts, and scores a candidate model against real reported floods. It
never promotes anything by itself: read `candidate_verdict.txt` in the run summary.

`.github/workflows/flood-alerts.yml` emails subscribers four times a day. It needs
the SMTP secrets (`SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`), the
`DATABASE_URL` secret pointing at the same database as the app, and the
`APP_BASE_URL` variable.

## 7. Before real users

- Run `python -m pytest tests -q` (63+ tests).
- Re-measure the operating point: `python evaluate_on_real_floods.py`.
- Read `SECURITY_AUDIT.md` and `DATA_SOURCES.md` for what is still assumed.

## 4. Health and readiness

| endpoint | meaning | use it for |
|---|---|---|
| `/healthz` | process is up; touches nothing else | container/platform **liveness** |
| `/readyz` | `SELECT 1` on the database, model + scaler loaded, decision policy and state profiles parse | load-balancer **readiness** (returns 503 with a per-component body) |

A 503 from `/readyz` means a dependency is broken, not that the process died — restarting
will not fix it. Read the `components` object in the response.

## 5. Error tracking (Sentry, optional)

Set `SENTRY_DSN` and the SDK initialises at import time; leave it empty and nothing happens
(no import cost, no network). What is configured:

- `environment` = `APP_ENV`, `release` = `APP_VERSION` or the git SHA;
- `traces_sample_rate` = `SENTRY_TRACES_SAMPLE_RATE` (default `0.05`);
- `send_default_pii=False`, so subscriber emails, coordinates and alert bodies never leave
  the server;
- handled 4xx (400/401/404/429) are dropped by a `before_send` filter, while unhandled 500s
  and background job failures are captured.

## 6. PostgreSQL parity notes

The application is written in portable SQL and `db.py` adapts the rest:

- `?` placeholders are rewritten to `%s` **outside quoted text**;
- generated ids come from `db.insert_id()`, which uses `RETURNING` on PostgreSQL (a bare
  `lastrowid` is `None` there, which silently broke prediction logging before);
- upserts use `ON CONFLICT ... DO UPDATE`, valid on SQLite 3.24+ and PostgreSQL;
- every request-scoped connection is closed in `teardown_appcontext`, so a PostgreSQL
  backend slot cannot leak when a handler raises.

Run the app against PostgreSQL with:

    DATABASE_URL=postgresql://user:pass@host:5432/flood python db_setup.py

`ensure_schema()` is idempotent on both backends (`CREATE TABLE IF NOT EXISTS`,
`ADD COLUMN IF NOT EXISTS` on PostgreSQL, a `PRAGMA table_info` probe on SQLite).

## 7. Docker

    docker build -f deploy/Dockerfile -t risingwaters:latest .
    docker run --rm -p 8000:8000 --env-file .env risingwaters:latest

Or the full stack (app + PostgreSQL) with `deploy/docker-compose.yml`:

    cp .env.example .env    # set SECRET_KEY and POSTGRES_PASSWORD
    docker compose -f deploy/docker-compose.yml up --build

The image runs as a non-root user and its Docker health check uses `/healthz`.
