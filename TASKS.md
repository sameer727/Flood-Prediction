# Task register

Conflicting task numbering arrived from two briefs (a "Task #8 sequence model" request and a
"Phases 1–9 geographic intelligence" program). This file is the single source of truth.

| ID | Title | Status | Commit |
|---|---|---|---|
| T14 | District Atlas (State → District → Block) | DONE | `99d475c` |
| T15 | Multilingual support | CANCELLED by user | — |
| T16 | Production hardening (Postgres parity, Sentry, readiness) | DONE | `4e109bc` |
| T8 | 30-day sequence model + Forecast Mode | DEFERRED until the upstream backfill completes (see below) | — |
| P1 | Administrative data modernization (LGD identifiers) | DONE for the registry/matcher/importer; LGD export is user-supplied | this commit |
| P2 | Village-level atlas (LGD villages, indexed storage) | BLOCKED: needs an LGD village export; schema + importer ready | — |
| P3 | Hydrologically accurate gauge selection | DONE (basin/flow-path tiers over HydroBASINS L07; HydroRIVERS absent, so no reach geometry) | this commit |
| P4 | Historical flood database expansion (≥100 events) | NOT STARTED — recommended next | — |
| P5 | Evidence-based flood attribution | NOT STARTED | — |
| P6 | Independent model evaluation on the expanded database | BLOCKED on P4/P5 | — |
| P7 | Atlas interface improvements | PARTIAL: basin association badge + warning shipped; basin/river names and per-gauge multiple-context still open (need HydroRIVERS + P4) | this commit |
| P8 | Data licensing and provenance | DONE (`DATA_LICENSES.md`, `data_provenance.json`, GADM artifacts de-tracked) | this commit |
| P9 | Tests and regression protection | CONTINUOUS (281 Python + 4 JS) | — |
| D1 | Vercel deployment: bundle 723.7 -> 280.3 MB measured (61.3%) | DONE locally; hosted build BLOCKED (no credentials) | 50d88f6 + this commit |
| D2 | Fix the import-time crash that failed dpl_8uaxVeVb8Nvbzz | DONE (build-time import is now safe) | this commit |

## Why T8 is deferred

The brief for T8 asks for a 30-day sequence model promoted only if it beats the locked XGBoost
on holdout PR AUC / Brier and real-flood PR. The upstream HydroBASINS rainfall features that
would give the sequence model its advantage are still only 36/64 gauges (blocked on Open-Meteo
HTTP 429), and the brief itself says to keep XGBoost when the 10-feature dataset does not beat
it. Building a 30-day window model is therefore a modelling exercise with a predictable
negative verdict and a large CPU/torch footprint. It is parked, not forgotten: the Forecast
Mode API contract it needs is part of P3/P4 work, and the sequence model can be trained once
P1–P4 land.

## Numbering rule

Where a phase and a task ID collide, the phase letter wins (`P4` ≠ `T4`). Old commits keep
their original titles; this table is the mapping.

## Phase 3 notes

Gauge association is now basin- and flow-path-aware, but the evidence stops at the HydroBASINS
level-07 polygon: HydroRIVERS is **not installed**, so no reach identity and no network distance
in kilometres exist. `network_distance_km` is therefore `null` everywhere rather than estimated
from degrees. The atlas is the only consumer; the production scorer is untouched.

**Known weakness to fix next in P3:** tier 4 (`same_main_basin`) has no distance cap, so a
same-basin gauge hundreds of kilometres away can win over a nearer cross-watershed one —
Madhya Pradesh's Dhar went from Indore (77 km) to Jabalpur (503 km). Either cap tier 4 at a
stated distance or require a shared river order, and record the rule in the artifact.

## Deployment notes (D1)

`LAMBDA_SIZE_EXCEEDED` was caused by one requirements.txt serving runtime, training and load
testing (xgboost GPU wheel 191.8 MB + nvidia-nccl, playwright 170.5 MB, matplotlib) plus 110 MB
of duplicate model archives tracked in git. Dependencies are now split, the production closure is
277.9 MB measured on real Linux wheels, and `.vercelignore` cuts the upload from 112.6 MB to
2.41 MB. Production now refuses to start without `SECRET_KEY` and `DATABASE_URL`.

Not yet done: an actual hosted `vercel build` (no credentials in this environment), and the
lazy-import refactor of app.py's research module imports (they cost no bundle size, but they are
why `pandas`/`pyshp` are still runtime dependencies).

## Deployment failure D2 (commit 50d88f6)

GitHub records the Vercel status as failed 5 seconds after the push (13:48:05 -> 13:48:10 UTC),
which is far too fast to be a dependency install. Cause: `_load_secret_key()` raised at import
when `VERCEL=1` (the platform sets it during the build), and `db.py` raised at import when
`APP_ENV=production` had no `DATABASE_URL`. Both are now non-fatal: the app boots, `/readyz`
reports the exact missing configuration, and database routes answer 503 instead of writing to a
throwaway file. `deploy/validate_config.py` checks this offline, and
`tests/test_deployment.py::test_vercel_build_import_never_raises` pins it.

Cause 2 (hypothesis, 6-second failure at c9a60bb): the `functions` block with
`excludeFiles` + `maxDuration: 60` added in 50d88f6 is validated against the account plan
before any build runs. vercel.json is now minimal (`$schema` + `regions`) and
`deploy/validate_config.py` refuses to let those properties return.

The earlier "69.5% reduction" compared a local measurement with the hosted 919.60 MB. The
defensible figure is local-to-local: 723.7 -> 280.3 MB, 61.3%. Hosted size remains unmeasured.

## Deployment outcome (verified)

Commit `ab868ad` deployed successfully: GitHub's Vercel status reports `success`, created 36 s
after the push. It differs from the failing `c9a60bb` only in `vercel.json`, which confirms the
`functions` / `maxDuration` block was the cause of the 5-6 second failures.

Still unverified, and honestly labelled as such: the hosted function size (needs an authenticated
`vercel inspect`) and any live route (the project answers every URL with Vercel's
deployment-protection SSO page). Neither can be resolved from this environment.

## Production database (D5)

Connecting a Neon/Postgres database used to leave a fresh instance with no tables: the runtime only
created the auth/alert tables, assuming `users` already existed. `db.ensure_schema()` now creates the
full schema from `db_setup.create_schema` (IF NOT EXISTS only, no destructive statements), invoked
once per process from a `before_request` hook so that build-time import never needs a database
connection. `/readyz` reports `database.schema.ok` separately from connectivity.

Blocked on the owner: Vercel environment variables and the Neon integration require an
authenticated account (`vercel whoami` is "Logged out"; no token in this environment). The exact
steps are in `deploy/PRODUCTION_VERIFICATION.md`.

## Production is live (D8/D9)

<https://flood-prediction-lemon.vercel.app> — Neon PostgreSQL connected through the Vercel
Marketplace, `DATABASE_URL`/`SECRET_KEY`/`APP_ENV` set for Production, `/readyz` reports `ready`,
and 16/16 live checks pass including persistence across a fresh serverless session.

Four defects only appeared against real PostgreSQL and are now fixed with regression tests:
identifier case folding (`row['Password']`), positional row access (`COUNT(*)[0]`), the psycopg
row factory being called for statements without a result set, and a concurrent `CREATE TABLE`
catalog race. Details and the measured function size are in `deploy/PRODUCTION_VERIFICATION.md`.

## Legacy data restored into production (this commit)

The "missing admin and missing 1,187-prediction history" was never a deployment fault: the app had
always run on a local SQLite file that the PostgreSQL move did not carry over. It is now in Neon:
9 accounts including both admins (original passwords work), 1,183 predictions and 1,183 weather
rows, with 8 orphaned rows from already-deleted accounts skipped with a printed warning. Details
in deploy/PRODUCTION_VERIFICATION.md; the tool is migrate_legacy_data.py.

Also fixed this commit: every page printed a hardcoded "Random Forest" label while the loaded
model has been a sigmoid-calibrated XGBoost since the retraining. The name now comes from the
artifact (app.describe_model), the nav "Model" link is back to the admin page /model-dashboard,
and 314 tests + 16/16 live checks pass.
