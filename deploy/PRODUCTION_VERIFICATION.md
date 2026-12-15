# Production verification — RisingWaters on Vercel

Last updated after commit `a1a…` (see the commit list at the end). This file separates what has
been **verified** from what is **blocked**, because the difference matters more than a green tick.

## Current production state

| Item | State |
|---|---|
| Vercel deployment | **PASS** — commits `ab868ad` and `bc3d0bb` report `success` |
| Function bundle | 280.3 MB measured locally; hosted size **not measured** (needs `vercel inspect`) |
| Production database | **BLOCKED** — no `DATABASE_URL` in the Vercel project |
| Database schema | Ready to self-initialise (see below) |
| Model / scaler / policy | Unchanged: `e16d1326`, `6e7bf8e8`, `71cda69c`, 10 features |
| Tests | 298 Python + 4 JavaScript passing |

The application currently answers `/login` with "Database not configured". That message is
deliberate: the app boots, reports the exact missing variable on `/readyz`, and refuses to write
to a throwaway file. It is not a crash.

## Why the database is missing

Vercel environment variables and Marketplace integrations can only be configured through an
authenticated account. `vercel whoami` reports **"Logged out"** on this machine, and there is no
`VERCEL_TOKEN` in the environment, so the following steps could not be performed from here:

* `vercel env add DATABASE_URL production`
* `vercel integration add neon` (or the dashboard button)
* `vercel deploy --prebuilt --prod`

Nothing else in the deployment path needs account access: pushes to `main` deploy automatically,
which is how `ab868ad` and `bc3d0bb` shipped.

## What was fixed so that adding the database is the *only* remaining step

A freshly provisioned managed PostgreSQL has **no tables**, and the previous code only created the
auth/alert tables at import time (which assumed `users` already existed). Two consequences were
possible and both are now impossible:

1. **First request after connecting a database** — `ensure_schema()` now creates the complete
   schema (`users`, `weather_data`, `predictions`, `alert_dispatches`, `auth_tokens`,
   `alert_subscriptions` plus indexes) using `IF NOT EXISTS` only. No DROP, no TRUNCATE, no data
   rewrite; safe on every cold start and safe under concurrent invocations.
2. **Build-time import** — the schema work is no longer done at import. It moved to a
   `before_request` hook that runs once per process, so `vercel build` never needs a database
   connection. This is the same failure class that broke `50d88f6`.

`db_setup.py` also stopped printing the connection string (it contains the password);
`redact_dsn()` keeps the user and host and masks the secret.

Verified by `tests/test_postgres_bootstrap.py` (6 tests): empty database gains all tables,
bootstrap is idempotent, `schema_status()` distinguishes "reachable but no schema" from "ready",
the PostgreSQL SQL dialect emits `SERIAL`/`TIMESTAMPTZ` and never a destructive statement, and a
DSN is never printed with its password.

## Remaining owner steps (about two minutes)

### Option A — dashboard (no CLI)

1. Project → **Storage** → **Create Database** → **Neon** → free plan → region near the functions
   (e.g. `aws-ap-south-1`, Mumbai) → **Connect** to `flood-prediction`, environment `Production`.
2. Project → **Settings → Environment Variables**, add for **Production**:
   * `APP_ENV=production`
   * `SECRET_KEY=<python -c "import secrets; print(secrets.token_hex(32))">`
3. **Deployments → Redeploy** (environment changes only apply to a new deployment).

The Neon integration usually injects `DATABASE_URL` (or `POSTGRES_URL` / `DATABASE_URL_UNPOOLED`).
If it injects a different name, add `DATABASE_URL` with the **pooled** connection string; the
driver is `psycopg[binary]`, and `?sslmode=require` must be present.

### Option B — CLI, once authenticated

```bash
npx vercel@latest login                     # browser approval (the only unavoidable manual step)
npx vercel@latest link                      # select the existing flood-prediction project
npx vercel@latest integration add neon      # free plan, connect to Production
npx vercel@latest env add APP_ENV production
npx vercel@latest env add SECRET_KEY production      # paste a 64-char hex value
npx vercel@latest pull --yes --environment=production
npx vercel@latest build --prod
npx vercel@latest deploy --prebuilt --prod
```

`deploy/validate_config.py` and `deploy/build_bundle_audit.py --check` run before any of this and
need no credentials.

## How to verify afterwards

```bash
# 1. readiness tells you exactly which component is unhappy
curl -s https://<your-alias>/readyz | python -m json.tool
#    want: {"status": "ready", ... "database": {"ok": true, ...}}

# 2. the schema exists
#    /readyz includes database.schema.ok

# 3. persistence survives a cold start
#    register a QA account -> wait for the function to go cold (or redeploy) -> log in again
```

To measure the real function size:

```bash
npx vercel@latest inspect <deployment-url> --logs
```

## Local development is unchanged

```bash
python -m pip install -r requirements-dev.txt
python db_setup.py          # creates data/flood_prediction.db
python app.py               # http://127.0.0.1:5001
```

SQLite remains the default; `DATABASE_URL` switches to PostgreSQL. `APP_ENV=production` requires
`DATABASE_URL` — otherwise the app runs in an explicitly degraded mode (`/readyz` 503, database
routes 503) instead of pretending to persist data.

## Rollback

* Previous deployment: Vercel → Deployments → choose the last good one → **Promote to Production**.
* Database: the schema bootstrap is additive only; there is no migration to roll back. If a
  database was connected by mistake, remove `DATABASE_URL` and redeploy — the app returns to the
  explicit "Database not configured" state without touching any data.
* Code: `git revert <commit>` and push; the push redeploys automatically.

## Free-tier usage

| Service | Plan | Limits that matter here |
|---|---|---|
| Vercel Hobby | free | 100 GB-hours/month, 500 MB function limit (this function: ~280 MB) |
| Neon free | free | 0.5 GB storage, autosuspend after idle, pooled connections |

Safeguards already in the code: SQLite/file caches are avoided in production, one connection per
request released in `teardown_appcontext`, existing 60/min limits on atlas endpoints, cached river
outlooks so page loads never call Open-Meteo, and the model is loaded once per process.

## Verified commit list

| Commit | Purpose |
|---|---|
| `50d88f6` | dependency split, `xgboost-cpu`, `.vercelignore`, runtime pins |
| `c9a60bb` | build-time import made safe; `/api/predict` unit labels |
| `ab868ad` | minimal `vercel.json` — first successful deployment |
| `bc3d0bb` | deployment documentation |
| *(this commit)* | runtime schema bootstrap, DSN redaction, probability/units and bootstrap tests |
