# Data Sources & Known Gaps

Every external source this app depends on, what consumes it, and what is knowingly missing.
Modeled on the transparency practice of neervazhvu.org, whose issue tracker showed that
external feeds fail silently unless each one reports its age - see `/api/data-status`.

## Live sources

| source | feeds | cadence | failure mode |
|---|---|---|---|
| Open-Meteo Forecast API | the form's current temperature/humidity/cloud auto-fill and the 7-day weather carousel (browser-side) | per page load | browser fetch fails, form keeps manual values; no server dependency |
| Open-Meteo Flood API (GloFAS) | `/api/river-outlook` 7-day discharge forecast, server-side, cached 30 min per gauge | a few updates/day upstream | HTTP 429 or downtime gives a 502 with a retry message; stale cache is served with `cached: true` and a fetched-at stamp |
| Open-Meteo Elevation API | street-level flood-margin verdict | per pin | falls back to a deterministic terrain estimate, labelled `Estimated Terrain Model` in the UI |
| BigDataCloud reverse geocoding | state/region label for map pins (browser-side) | per pin | falls back to nearest-state matching in `static/js/main.js` |

Freshness of everything server-side (model file, state profiles, gauge thresholds, forecast
cache age) is queryable at `/api/data-status`, so a stale feed is visible instead of silent.

## Collected and derived artifacts

| artifact | built by | contents |
|---|---|---|
| data/dated/flood_dated.csv | build_dated_dataset.py | 199,584 station-days, 58 gauges, 2015-2024 (Open-Meteo archive + Flood API); not committed (40 MB, rebuildable) |
| data/dated/state_profiles.json | derive_state_profiles.py | per-state starting values = nearest gauge's 95th-percentile day (committed) |
| data/dated/station_thresholds.json | derive_station_thresholds.py | per-gauge discharge percentiles p50/p80/p90/p95 backing the river outlook (committed) |
| data/dated/flood_real_labels.csv | joined from the GFD catalog | 511 reported flood days 2015-2018, the evaluation yardstick (committed) |

## Known gaps and deliberate omissions

- `Drainage Capacity` is a constant (55) in the collected dataset: no public drainage
  inventory exists at gauge grain. The model learns to ignore it; the form still accepts it
  because the synthetic-era model used it.
- `River Water Level` is a rating-curve proxy of discharge (monotone, ordering preserved),
  not measured stage. No free public stage feed covers these gauges.
- Real flood reports stop at 2018 in the GFD catalog, so ground-truth evaluation covers one
  out-of-time year (2018). Post-2018 rows are labelled by the discharge proxy only.
- GloFAS discharge is modelled, not gauged: large rivers are represented well, small
  tributaries less so.
- Free-tier rate limits: Open-Meteo throttles bursts (HTTP 429); collectors back off
  45 s per retry and cache per station. The river outlook is additionally rate limited
  (30 requests / 5 min per client) so one user cannot exhaust the quota for everyone.
- No dam-release telemetry: upstream reservoir operations (the strongest short-term flood
  driver on regulated rivers) are not ingested. neervazhvu.org scrapes WRIS/CWC and state
  board feeds for reservoir storage; adopting that scraper pattern is the highest-value
  data integration left for this project.


## Adapters added 2026-12-14

| source | status | where |
|---|---|---|
| Catchment-mean rainfall (5-point cross per gauge) | working, pilot on 6 gauges, resumable | `catchment_rainfall.py` -> `data/dated/catchment_rain.csv` |
| Reservoir / dam levels | contract ready, needs a filled local file | `reservoir_feed.py`, `data/reservoir/README.md`, `GET /api/reservoir-status` |
| Flood events 2019-2024 | provisional hand-curated, 15 events | `data/global/flood_events_curated.csv`, `--include-curated` |
| Real gauge stage (CWC) | blocked: JS app, no documented endpoint | River Water Level stays a rating-curve proxy |
| India-WRIS live reservoir API | blocked: no stable free endpoint | fill the local file by hand or from a scheduled export |


## Real flood report ingestion (Task #1, 2026-12-15)

Ground truth past the GFD 2018 cutoff now comes through a validated pipeline rather
than a hand-edited CSV:

    data/raw/flood_reports/{emdat,indofloods,sdma_ndma}/   drop zones
    python ingest_flood_reports.py --min-year 2019
    -> data/processed/flood_events_canonical.csv
    -> data/processed/flood_events_ingestion_report.json

Contracts: `flood_event_schema.py` (strict validation, alias normalisation, deterministic
ids), `data/raw/flood_reports/README_SCHEMA.md` (source-by-source column rules),
`--quarantine-invalid` (rejected rows + exact reasons), and deterministic deduplication
with precedence `indofloods > sdma_ndma > curated > emdat`.

`evaluate_on_real_floods.py` now prints the unchanged 2018 GFD baseline plus two
canonical windows (2019+ and the strict 2022-07-25 -> 2024-12-31 holdout). Thresholds are
read from `decision_policy.json` and never re-fitted, so the two tables stay comparable.

**Finding to fix next:** `state_profiles.json` reference gauges cross state borders -
Karnataka -> Panaji (203 km, Goa's gauge) and Sikkim -> Bhagalpur (296 km, Bihar's gauge).
The evaluator refuses to attribute a flood across more than 200 km and reports those two
events as unmatched rather than scoring the wrong river. Re-deriving the references with
one-gauge-per-state assignment is the follow-up; it also affects per-state cutoffs, the
atlas and the alert subscriptions for those two states.
