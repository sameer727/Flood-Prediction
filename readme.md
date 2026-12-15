# 🌊 Rising Waters — ML flood prediction & early warning

A Flask web application and modelling pipeline that turns free meteorological and hydrological
data into a **calibrated flood probability**, a per-state outlook and email alerts — with the
measured limitations shown to the user rather than hidden.

Built with Python 3.12, Flask, XGBoost and SQLite/PostgreSQL. The live numbers are always on
`/model-performance` (sourced from committed artifacts, never typed into a template).

---

## What it actually measures

| evaluation | result |
|---|---|
| 2018 reported floods (Dartmouth/GFD) | ROC AUC **0.877** · PR AUC **0.439** · Brier **0.0030** · ECE **0.0109** |
| untouched holdout 2022-07-25 → 2024-12-31 | F2 **0.6328** · missed-flood rate **15.7%** · Brier **0.041** · ECE **0.020** |
| split-conformal interval | ±0.035 at 90% nominal, **87.1% empirical** coverage on the holdout |
| 2019+ canonical reported events | 15 events, 12 caught (**event recall 0.80**), ROC AUC **0.921** |

The training label is a **discharge proxy** (each gauge's own 95th percentile), not a reported
flood; only the yardstick above uses real events. Read `MODEL_QUALITY.md` and `DATA_SOURCES.md`
before quoting any number.

**Known physical limit:** the 2023-10-04 Sikkim (Teesta) disaster was a glacial lake outburst,
not a rainfall event — the model scores it at p≈0.014 and no rainfall gauge can fix that.

---

## Quick start

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows;  source .venv/bin/activate on Linux/macOS
pip install -r requirements.txt

copy .env.example .env            # then set SECRET_KEY
python db_setup.py                # schema + first admin (idempotent)
python app.py                     # http://127.0.0.1:5001
```

On Linux/macOS serve it with gunicorn instead: `gunicorn -c deploy/gunicorn.conf.py app:app`.

---

## Production

| topic | where |
|---|---|
| environment variables (all of them) | `.env.example` |
| Docker image (non-root, gunicorn, healthcheck) | `deploy/Dockerfile` |
| app + PostgreSQL stack | `deploy/docker-compose.yml` |
| proxy, TLS, Sentry, readiness, parity notes | `deploy/README.md` |

```bash
docker compose -f deploy/docker-compose.yml up --build
```

- `APP_ENV=production` **refuses to start** if `SECRET_KEY` is a placeholder or < 32 chars.
- `DATABASE_URL=postgresql://…` switches backend; the SQL is portable and `db.py` adapts the
  rest (`?`→`%s` outside quoted text, `RETURNING` for generated ids, `ON CONFLICT` upserts,
  connections closed in `teardown_appcontext`).
- `SENTRY_DSN` (optional) enables error tracking with `send_default_pii=False`; handled 4xx is
  filtered out, unhandled 500s are captured. Unset means the SDK is never imported.

### Health

| endpoint | meaning |
|---|---|
| `GET /healthz` | liveness: process up, model loaded, backend name |
| `GET /readyz` | readiness: `SELECT 1`, model + scaler, `decision_policy.json` and `state_profiles.json` parse → 200, else **503** with a per-component body |

---

## Tests

```bash
python -m pytest -q                 # 213 Python tests + subtests
node --test tests/location.test.cjs  # 4 JavaScript tests
```

Everything is hermetic: no network, no Open-Meteo calls, no live database required.

---

## How the model and data fit together

```
data/dated/parts/<Gauge>/<decade>.csv   →  flood_dated.csv        (220,968 station-days, 62 gauges)
data/hydrobasins/                       →  upstream basins, dam→gauge links
data/dated/{state_profiles,decision_policy,station_thresholds}.json  → per-state cutoffs
models/flood_model.pkl + scaler.save    →  the shipped model (10 features)
```

| script | purpose |
|---|---|
| `build_dated_dataset.py` | resumable, decade-chunked, schema-validated collection |
| `derive_state_profiles.py`, `derive_station_states.py` | in-state gauge ground truth (30/30 states) |
| `hydrobasins_catchment.py`, `catchment_rainfall.py` | watershed polygons and upstream rainfall |
| `calibrate_decision_policy.py` | split-conformal + per-state cutoffs, **validation window only** |
| `evaluate_on_real_floods.py` | the real-flood yardstick above |
| `build_calibration_view.py`, `model_transparency.py` | reliability bins and the dashboard payload |
| `train_improved.py --temporal-split --calibrate sigmoid` | training (chronological 60/15/25) |

Leakage rules the repository enforces: chronological splits only, calibrators/conformal fitted
on the validation window, and the holdout is never used for fitting.

---

## Limitations we do not hide

1. The training label is a discharge proxy; real reported events are rare and hand-curated.
2. The model cannot see dam operations (no free verifiable Indian reservoir feed exists — the
   probe log is in `DATA_SOURCES.md`).
3. Upstream watershed rainfall is only partially backfilled (the dashboard shows the live count);
   missing upstream data is `NaN`, never `0`.
4. Conformal intervals under-cover slightly on the holdout (87.1% vs 90% nominal) — shown, not
   adjusted away.
5. High probability bins over-predict: the 0.9–1.0 bin predicts 0.954 and observes 0.729.
6. Glacial lake outbursts, embankment breaches and drainage failures are outside the feature set.
7. Administrative boundaries come from GADM 4.1, which forbids redistribution: the atlas
   artifact is **not** in this repository. Build it locally with
   `python fetch_admin_boundaries.py && python build_district_atlas.py && python build_admin_registry.py`
   (see `data/atlas/README.md`). Without it the app runs and the atlas page shows an empty state.
8. Gauge association is basin- and flow-path-aware (HydroBASINS level 07 `NEXT_DOWN`) but stops
   at the polygon: HydroRIVERS is not installed, so there is no reach identity and no network
   distance in kilometres — `network_distance_km` is `null`, never estimated from degrees.
   Only 35% of districts are hydrologically connected (same sub-basin or on the flow path);
   30% fall back to a same-basin gauge and 34% to an in-state gauge in another watershed, which
   is flagged. Reassigning away from the closest gauge costs a mean +120 km in district terms.
   Tier 4 has no distance cap, and that hurts: Madhya Pradesh's Dhar moved from Indore (77 km,
   different watershed) to Jabalpur (503 km, same MAIN_BAS). Defensible hydrologically, poor as
   operator context. Capping tier 4 (or requiring a shared river order) is the next refinement,
   and it is deliberately not done silently here.
9. LGD (Local Government Directory) codes are not bundled either - `import_lgd.py` consumes an
   export you obtain yourself, and until then every `lgd_code` is `null` with an explicit
   `unavailable` status.

---

## Repository layout

```
app.py                 Flask app, routes, security headers, /readyz
db.py / db_setup.py    dual-backend database layer and idempotent schema
model_transparency.py  the dashboard payload (single source of truth)
live_features.py       inference-time upstream features (parity with training)
templates/, static/    UI (dark mode, responsive)
models/                shipped model artifacts + backups/
gauge_association.py   basin/flow-path gauge tiers over HydroBASINS level 07
audit_hydrological_data.py  what hydrological data is actually on disk (and what is not)
build_admin_registry.py  typed state/district/sub-district registry + LGD matcher
import_lgd.py          validated importer for a user-supplied LGD export
build_provenance.py    regenerates data_provenance.json (licences + artifact hashes)
data/                  committed artifacts; GADM derivatives and heavy data are gitignored
deploy/, .github/      Docker, compose, docs, CI workflows
tests/                 hermetic test suite
```

More detail: `DATA_SOURCES.md` (every data source and its probe status), `DATA_LICENSES.md`
(licence terms per dataset and what is therefore not redistributed), `data_provenance.json`
(machine-readable, hash-checked with `python build_provenance.py --check`), `TASKS.md`
(the task/phase register), `MODEL_QUALITY.md`
(ablation history and rejected candidates), `SECURITY_AUDIT.md`, `TRAINING_REPORT.md`,
`deploy/README.md`.
