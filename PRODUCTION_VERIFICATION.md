# Production verification — RisingWaters on Vercel

Verified live on **2026-12-15** against <https://flood-prediction-lemon.vercel.app>.

| Item | Result |
|---|---|
| Vercel deployment | **READY** (production alias `flood-prediction-lemon.vercel.app`) |
| Hosted function size | **54.37 MB** (`vercel inspect` -> `lambda.size = 57,013,329 bytes`; limit 500 MB) |
| Database | **Neon PostgreSQL**, connected through the Vercel Marketplace integration |
| `DATABASE_URL` | present in Production (injected by the Neon integration) |
| `SECRET_KEY` | present in Production, stored as a Secret, 64 hex chars |
| `APP_ENV` | `production` |
| Schema | created on first request; `/readyz` reports `database.schema.ok = true` |
| Model | loaded, `/readyz` `model.ok = true`, 10 features |
| Live end-to-end checks | **16 / 16 passed** (`deploy/live_e2e_check.py`) |

## Live verification results

```
PASS  public /                               200   5531B   224ms
PASS  public /login                          200   3666B   169ms
PASS  public /register                       200   5577B   173ms
PASS  register                               200  3249ms
PASS  login                                  200  3962ms
PASS  auth page /dashboard                   200   5241B  1864ms
PASS  auth page /Predict                     200  39180B  1807ms
PASS  auth page /history                     200   3870B  1705ms
PASS  POST /api/predict                      200  3786ms
PASS  probability units + bounds             p=61.6% frac=0.616 thr=0.12 band=warn pred=1
PASS  alert subscribe                        200
PASS  alert list contains Assam              200  [{"min_band": "watch", "state": "Assam"}]
PASS  logged-out user redirected /dashboard  200
PASS  re-login in a NEW session              200  3996ms   <- different serverless instance
PASS  prediction history survived logout/login 200  7123B
PASS  alert subscription survived logout/login     persisted
```

Additional surfaces, authenticated:

| Route | Status |
|---|---|
| `/model-performance` | 200 (31,865 B) |
| `/atlas` | 200 (36,934 B) — explicit empty state, see limitations |
| `/api/model-transparency` | 200 |
| `/history/export` | 200 (5,455 B CSV) |
| `/readyz` | 200 `ready`, `database.backend=postgresql`, `secret_key.source=environment` |
| `/api/atlas/hierarchy`, `/api/atlas/hydrology` | 404 `{"error":"atlas artifact missing"}` — deliberate |

## Defects found and fixed by running the real deployment

Four bugs were invisible to 300 passing local tests because SQLite masks them:

1. **`KeyError: 'Password'` on login.** PostgreSQL folds unquoted identifiers to lower case, so
   `SELECT * FROM users` yields `user_id`/`password` while the app reads `row['Password']`.
   Fixed with `db.CaseInsensitiveRow` as the psycopg row factory — one place, every query.
2. **`KeyError: 0` on `/dashboard`.** `sqlite3.Row` supports positional access and the dashboard
   aggregates use `.fetchone()[0]`. `CaseInsensitiveRow` now resolves integer keys by position.
3. **`'NoneType' object is not iterable` on every write.** psycopg calls the row factory for
   INSERT/UPDATE too, where `cursor.description` is `None`; the factory iterated it. Registration
   tokens and `POST /api/alerts/subscribe` both failed. The factory now passes tuples through.
4. **`UniqueViolation` on `pg_type_typname_nsp_index`** during the first cold start: two instances
   ran `CREATE TABLE IF NOT EXISTS` concurrently. `ensure_schema` now takes a transaction-scoped
   advisory lock and treats a residual catalog race as success.

Each has a regression test in `tests/test_postgres_bootstrap.py`.

## Provisioned infrastructure

| Resource | Detail |
|---|---|
| Provider | Neon (Vercel Marketplace integration, free plan) |
| Resource name | `risingwaters` |
| Region | provider default for the team |
| Variables injected | `DATABASE_URL` (pooled), `DATABASE_URL_UNPOOLED`, `POSTGRES_*`, `PG*`, `NEON_*` |
| Cost | **0** — free tier, no paid feature enabled |

The Neon Marketplace terms were accepted through the CLI (`vercel integration accept-terms neon
--yes`) on the project owner's behalf as part of the authorised provisioning step.

## Operational notes

* **Schema bootstrap** is idempotent and only ever issues `CREATE ... IF NOT EXISTS`. No DROP,
  TRUNCATE or data rewrite exists in the path.
* **Local development** still uses SQLite (`python db_setup.py`, `python app.py`) and is unchanged.
* **QA accounts** created by the automated verification are all prefixed `qa.` (for example
  `qa.risingwaters.<epoch>@example.com`). They are ordinary registrations and can be deleted from
  the admin user-management page.
* **Atlas** stays unavailable in production by licence: GADM forbids redistributing data or
  derivatives, so the artifact is gitignored and rebuilt locally
  (`python fetch_admin_boundaries.py && python build_district_atlas.py`). The API says
  `atlas artifact missing` rather than inventing geography.
* **Rollback**: Vercel -> Deployments -> promote the previous Ready deployment. Database rollback
  is unnecessary: the schema is additive only.

## Measured function size, honestly

`vercel inspect` reports `lambda.size = 54.37 MB` for the deployed function. Vercel installs
`requirements.txt` into a dependency layer next to the function, so the local dependency closure
(277.9 MB) is not part of that figure. The two numbers are not directly comparable with the
original 919.60 MB "total bundle size" error; what is verifiable is that this build was accepted
and the function reports 54.37 MB against a 500 MB limit.

## Test status

| Suite | Result |
|---|---|
| Python (`python -m pytest`) | **302 passed**, 0 failed, 0 skipped in the suite proper |
| JavaScript (`node --test tests/location.test.cjs`) | **4 passed** |
| Live end-to-end (`deploy/live_e2e_check.py`) | **16 / 16 passed** |
| `deploy/validate_config.py` | 5 / 5 PASS |

## Remaining limitations

1. Atlas geography is absent in production by licence (stated above), so district pages show an
   empty state instead of districts.
2. River forecast panels depend on the in-memory cache; a cold start shows "no cached forecast"
   rather than calling Open-Meteo during a page load.
3. Upstream rainfall features remain partially backfilled (35 of 62 gauges), unchanged by this
   work.
4. Mobile layout was verified only through the responsive CSS and viewport meta tag; no device
   screenshot was captured in this environment.

## Legacy data migration (2026-12-15, late)

The production database started empty because the app had always run on a local SQLite file that
was never carried over. That file (9 users including both admins with their original password
hashes, 1,187 weather rows, 1,187 predictions) was copied into Neon with
`migrate_legacy_data.py`, executed inside the deployment through a temporary token-guarded
endpoint that was removed immediately after the run.

Verified after the migration:

| Table | Rows in production |
|---|---|
| users | 9 legacy accounts (ids 1001-1021) + 1 newer registration (id 9) |
| predictions | 1,183 legacy + newer ones; the legacy ids continue the old numbering shifted by +1000 |
| weather_data | 1,183 legacy + newer ones |
| alert_subscriptions | 0 (the legacy file had none) |

Stated honestly:

* **8 rows were skipped, with a printed warning, not silently**: 4 weather rows and 4 predictions
  belonged to User_ID 10/12/14/16 - accounts that had already been deleted inside the old app, so
  their children were orphans there too. Importing them would have meant inventing placeholder
  accounts; they were left out instead.
* **Imported ids are shifted by a fixed +1000** because the live database already contained rows
  with ids 3-10. The offset is a constant, so a re-run maps every row to the id it inserted
  before - a re-run was executed and recognised all 2,375 rows as present.
* **11 automated QA accounts were purged** before the import (they would have collided with the
  legacy ids); a real registration made in between was kept untouched, along with its data.
* The serial sequences were moved past the imported ids: the next registration received 1022 and
  the next prediction continued past 7481, verified live.
* Old passwords work unchanged: the werkzeug hashes were copied, not regenerated.

The migration tool stays in the repo (`migrate_legacy_data.py`, 7 tests) and is reusable against
any target via `--database-url`.
