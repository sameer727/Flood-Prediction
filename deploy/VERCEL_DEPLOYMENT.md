# Deploying RisingWaters on Vercel

Status: two deployment failures have now been diagnosed and fixed. **No Vercel build has been
run from this environment** — no deployment credentials exist here, so the hosted function size
is still unmeasured. Everything labelled *measured* was measured locally with real Linux wheels;
everything labelled *owner step* requires your account.

### Deployment history (evidence from GitHub commit statuses)

| Commit | Outcome | What it proved |
|---|---|---|
| `05dd7d7` | failed, `LAMBDA_SIZE_EXCEEDED` 919.60 MB | one requirements.txt installed everything |
| `0a8d93d`, `5081db9` | failed | the bundle was still over the limit |
| `50d88f6` | failed **5 seconds** after the push | *not* a size failure: the function could not be imported |

A five-second failure cannot be a dependency install. Reproduced locally: the platform sets
`VERCEL=1` while building the function, and the previous commit raised `RuntimeError` at import
time from `_load_secret_key()`. `APP_ENV=production` without `DATABASE_URL` raised from `db.py`
the same way. Both now degrade instead of crashing, so the builder can always import the app.

### Corrected reduction figures

The earlier "69.5% reduction" compared a locally measured 280.3 MB with the *hosted* 919.60 MB,
which are different quantities (the hosted figure includes the Python runtime layer). The
defensible statement is local-to-local:

| | Before | After |
|---|---|---|
| Measured packages + upload (local) | 723.7 MB | **280.3 MB** |
| Reduction | | **443.4 MB, 61.3%** |
| Hosted function size | 919.60 MB (reported by Vercel) | **NOT MEASURED** |

## 1. Why the deployment failed

`LAMBDA_SIZE_EXCEEDED: 919.60 MB > 500 MB` at commit `05dd7d7`. Root causes, in order of size:

| Cause | Size | Evidence |
|---|---|---|
| `requirements.txt` was one file for runtime, training, GIS and load testing | — | Vercel installs every line into the function |
| `xgboost` (GPU-capable Linux wheel) + `nvidia-nccl` | 191.8 MB | wheel measured at manylinux_2_28/cp312 |
| `playwright` | 170.5 MB | never imported by `app.py` |
| `scipy` + `numpy` + `pandas` + `scikit-learn` | 239.4 MB | required, kept |
| `matplotlib` (+ fonttools, pillow, contourpy) | ~54 MB | imported only by `train.py` |
| duplicate model archives and download bundles tracked in git | 110.2 MB | `models (2)/`, `colab_candidate/`, `models.zip`, `flood_colab_bundle.zip` |
| no `vercel.json` / `.vercelignore` / `.python-version` | — | nothing constrained the bundle |

`deploy/vercel_bundle_audit.json` holds the full per-package table with a verdict per package;
`deploy/vercel_bundle_report.json` holds before/after totals. Regenerate both with:

```bash
python deploy/build_bundle_audit.py
python deploy/build_bundle_audit.py --check   # fails above 500 MB, warns above 350 MB
```

## 2. What changed

* **`requirements.txt`** now contains only what `app.py` imports (23 wheels, 277.9 MB), with the
  numerical stack pinned exactly — the model is a pickled scikit-learn pipeline.
* **`xgboost-cpu==3.3.0`** replaces `xgboost` on Linux: 18.56 MB instead of 191.8 MB, no NVIDIA
  dependency, and predictions reproduce bit-for-bit (see §3).
* **Split files**: `requirements-dev.txt`, `requirements-training.txt`, `requirements-geo.txt`,
  `requirements-loadtest.txt`. `deploy/legacy_requirements.txt` is kept only for the audit.
* **`vercel.json`** sets `excludeFiles` for the function; **`.vercelignore`** keeps 110.2 MB of
  archives and raw geodata out of the upload; **`.python-version`** pins 3.12.
* **`db.py`** never raises at import. In production without `DATABASE_URL` it reports
  `DATABASE_READY = False` with a reason, `/readyz` returns 503 naming the missing variable, and
  every database call raises `DatabaseUnavailable` (answered as 503) instead of writing to a
  throwaway file. Outside production, SQLite on a writable filesystem works as before.
* **`app.py`** never raises at import either. Without `SECRET_KEY` it generates an ephemeral key,
  warns, records `SECRET_KEY_SOURCE = 'generated_ephemeral'`, and `/readyz` reports
  `secret_key.ok = false`, so the misconfiguration is visible instead of fatal.
* **`/api/predict`** labels its units: `probability` is a percentage (`1.5` means 1.5%) while
  `decision_threshold` is a fraction, with `probability_fraction`, `decision_threshold_percent`,
  `probability_unit` and `conformal_unit` added so a client cannot compare the two by accident.

### Degraded-but-honest production contract

| Situation | Behaviour |
|---|---|
| No `SECRET_KEY` | boots with an ephemeral key; `/readyz` `secret_key.ok=false`; sessions do not survive a restart |
| No `DATABASE_URL` | boots; `/readyz` 503 with the reason; database routes 503; public pages work |
| Atlas artifact absent (licensed data) | atlas page shows an explicit empty state; no fabricated risk |
| Forecast cache cold | "no cached forecast" instead of calling Open-Meteo on a page load |

## 3. Model compatibility (measured here, not assumed)

Reference probabilities from the development environment:

```
[0.0126618042, 0.0133522666, 0.0140349025, 0.0123287395, 0.0124326263, 0.0121042503,
 0.0127738757, 0.0127091126, 0.0240618733, 0.0132505464, 0.0161095937, 0.0119879827]
```

| Environment | Result |
|---|---|
| `xgboost==3.3.0`, sklearn 1.9.0, numpy 2.5.0 (today) | reference |
| `xgboost-cpu==3.3.0`, sklearn 1.9.0, numpy 2.5.0 | identical to 10 decimals |
| `xgboost-cpu==3.3.0`, sklearn 1.9.0, numpy 2.2.6, scipy 1.16.3 | identical to 10 decimals |
| `xgboost-cpu==3.3.0`, sklearn 1.7.2, numpy 2.2.6, scipy 1.16.3 | identical to 10 decimals |
| sklearn **1.10.0** (upgrade beyond the pickled version) | **degenerate output — do not upgrade** |

That last row is why `requirements.txt` pins exact versions. The failing deployment was
unpinned, so it was already unpickling under whatever sklearn PyPI served.

## 4. Owner steps

### 4.1 Environment variables (Vercel → Project → Settings → Environment Variables)

```env
APP_ENV=production
SECRET_KEY=<python -c "import secrets; print(secrets.token_hex(32))">
DATABASE_URL=postgresql://user:pass@host:5432/dbname?sslmode=require
SESSION_COOKIE_SECURE=1
TRUST_PROXY=1
HSTS=1
# optional
SENTRY_DSN=
APP_VERSION=2026.12
```

`SECRET_KEY` and `DATABASE_URL` are mandatory: the app now refuses to boot without them in
production. Do not set `SECRET_KEY` in the repository — only in the dashboard.

### 4.2 A PostgreSQL database

Any managed PostgreSQL works (Neon, Supabase, Railway, Aiven, RDS). The free tiers are enough
for this app; nothing here needs a paid plan. Create the database, copy the connection string
into `DATABASE_URL`, and the schema is created on first request (`database.ensure_schema()`).

Verify after deploy: register a user, restart a function (or wait for it to go cold), log in
again. If the account survives, persistence is real. If registration fails with a 500, the
connection string is wrong — check `/readyz`, which reports the database component separately.

### 4.3 Deploy

```bash
# 0. verify the configuration offline before spending a build (no credentials needed)
python deploy/validate_config.py
python deploy/build_bundle_audit.py --check

# 1. link, build and deploy
npx vercel@latest link            # or use the dashboard import
npx vercel pull --yes --environment=production
npx vercel build --prod           # prints the function size, must stay under 500 MB
npx vercel deploy --prebuilt --prod
```

If the build fails, the log is the only source of truth:
`npx vercel inspect dpl_<id> --logs`.

Watch the build log for the reported function size. It should be in the ~285–320 MB range
(280.3 MB measured inputs + the Python 3.12 runtime layer).

### 4.4 What to expect at runtime

* `/`, `/login`, `/register`, `/healthz`, `/readyz`, static assets: public.
* `/dashboard`, `/predict`, `/api/*`, `/atlas`, `/model-performance`: login required.
* `/atlas` renders an explicit "atlas unavailable" state: the GADM-derived artifact is
  **deliberately not redistributed** (see `DATA_LICENSES.md`). That is a licensing decision, not
  a deployment failure — the administrative registry still lists states and districts.
* River outlooks come from the in-memory cache only; a cold start shows "no cached forecast"
  rather than calling Open-Meteo during a page load.

## 5. Why not simply move to another provider

The measured 280.3 MB fits the 500 MB limit with ~220 MB of headroom, so the fallback options in
the brief (split functions, external backend, Large Functions beta) are not needed. If a future
build exceeds 500 MB, the first lever is `scipy`/`pandas` (171 MB combined), not the platform.

## 6. Verification performed here

| Check | Result |
|---|---|
| Production dependency closure measured on Linux wheels | 277.9 MB |
| Upload footprint after `.vercelignore` | 2.41 MB / 122 files (from 112.6 MB) |
| Model + scaler load with `xgboost-cpu` | PASS, bit-identical |
| Production artifact hashes unchanged | PASS (model `e16d1326`, scaler `6e7bf8e8`, policy `71cda69c`) |
| Python test suite | 271 passed |
| JavaScript tests | 4 passed |
| `deploy/validate_config.py` (schema, entrypoint, pin, ignore rules, secrets) | PASS |
| Build-time import with `VERCEL=1` and an empty environment | PASS (this was the `50d88f6` failure) |
| Production without `DATABASE_URL` gives `/readyz` 503 and DB routes 503 | PASS |
| `/api/predict` unit labels agree with the threshold comparison | PASS |
| Actual `vercel build` | **NOT TESTED** — no credentials in this environment |
