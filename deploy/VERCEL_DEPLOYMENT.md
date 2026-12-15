# Deploying RisingWaters on Vercel

Status: the bundle has been reduced from **919.60 MB to a measured 280.3 MB** (packages +
upload), but **no Vercel build has been run from this environment** — there are no Vercel
credentials here. Everything below that is labelled *measured* was measured locally with real
Linux wheels. Everything labelled *owner step* requires your account.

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
* **`db.py`** refuses to start in production without `DATABASE_URL` (a read-only, ephemeral
  filesystem would silently lose every user and prediction) and falls back to the temp directory
  only outside production.
* **`app.py`** refuses to generate a `SECRET_KEY` on a serverless host: sessions must survive cold
  starts, so the key has to come from the environment.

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
npx vercel@latest link            # or use the dashboard import
npx vercel pull --yes --environment=production
npx vercel build --prod           # prints the function size, must stay under 500 MB
npx vercel deploy --prebuilt --prod
```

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
| Actual `vercel build` | **NOT TESTED** — no credentials in this environment |
