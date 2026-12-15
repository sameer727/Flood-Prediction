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


## Station-to-state integrity fix (2026-12-15)

The audit of all 30 states against an India state-boundary layer (point-in-polygon on
every gauge coordinate) found eight cross-border reference gauges and three far proxies.
Worst cases: Karnataka -> Panaji (Goa, 203 km) and Sikkim -> Bhagalpur (Bihar, 296 km), so
those states' cutoffs, atlas entries and alert bands were driven by another state's river.

New rule in `derive_state_profiles.py`: a state may only reference a gauge whose
ground-truth state is itself (`data/dated/station_states.csv`, generated by
point-in-polygon, with a documented override for Hyderabad because the boundary layer
predates the 2014 Telangana split). A state with no in-state gauge is marked
`supported: false` with the reason, the nearest *unusable* neighbour for context, and the
exact station to collect or add. Nothing is pointed at a neighbour's river any more.

Result: **24 of 30 states** are represented by an in-state gauge (4 flagged `far_proxy`:
Gujarat, Jammu & Kashmir, Karnataka, Maharashtra). Six are explicitly unsupported, with
the fix queued for the gauge-expansion task:

| state | reason | action |
|---|---|---|
| Arunachal Pradesh | Itanagar defined, not collected | collect Itanagar (27.08 N, 93.61 E) |
| Nagaland | Kohima defined, not collected | collect Kohima (25.57 N, 94.11 E) |
| Sikkim | Gangtok defined, not collected | collect Gangtok (27.33 N, 88.61 E) |
| Haryana | no gauge in state | add Karnal (29.69 N, 76.99 E) or Gurugram (28.46 N, 77.03 E) |
| Rajasthan | no gauge in state | add Kota (25.21 N, 75.86 E) or Jaipur (26.91 N, 75.79 E) |
| West Bengal | no gauge in state | add Kolkata (22.57 N, 88.36 E) or Siliguri (26.73 N, 88.40 E) |

Downstream behaviour for uncovered states: `decision_policy.json` carries an explicit
`unsupported_states` block and no cutoff, `/api/alerts/subscribe` rejects them with the
reason, the atlas shows "No in-state gauge yet" instead of a neighbour's gauge and hides
its coordinates, and the alert sender skips them even if a stale subscription row exists.

Verification: the 2018 GFD baseline is unchanged at **ROC AUC 0.877 / PR AUC 0.439**.
Canonical 2019+ coverage improved from 13 to 14 matched events (Karnataka now scored at
Bengaluru, its own gauge, instead of being refused); Sikkim remains unmatched for the
correct reason - it has no gauge. Supported-state cutoffs are 17 of 30 (24 supported, 7
of those lack enough validation rows for their own cutoff and fall back to the global
one). 116 tests pass, including the new integrity suite.


## Upstream catchment rainfall via HydroBASINS (Task #4, 2026-12-15)

The 5-point radial sampling around a gauge mixed in rain from other watersheds and missed
the monsoon 200 km upstream that actually produces the flood wave. Replaced with a
watershed-aware pipeline:

| step | command | output |
|---|---|---|
| layer download (21 MB, gitignored) | `python fetch_hydrobasins.py` | `data/hydrobasins/hybas_as_lev07_v1c.*` |
| watershed graph per gauge | `python hydrobasins_catchment.py` | `data/hydrobasins/station_upstream_basins.json` (committed) |
| rainfall collection (resumable) | `python catchment_rainfall.py --mode basins` | per-gauge parts + `upstream_rain_summary.json` |
| causal features | `python upstream_features.py` | `upstream_features.csv` |
| ablation + promotion gate | `python ablation_upstream.py` | `upstream_ablation_report.json` |

Resolved coverage: 61 of 61 Indian gauges mapped from 8,811 HydroBASINS level-07 polygons,
0 failures, 5 boundary snaps (max 5.4 km), 16 sliver anchors escalated one step downstream
(level 07 draws river main stems as separate polygons: Patna sat in a 111 km2 sliver with
no upstream children, while its outlet polygon carries 776,000 km2). Upstream area: min
544 km2, median 18,129 km2, max 827,324 km2 (Brahmaputra at Tezpur). 31 gauges are
headwater/coastal with no far band; their three up_far features stay NaN by design, never
zero, and the model pipeline imputes them.

Rainfall collected: 12 of 56 gauges (75 grid cells, 43,836 station-days) in this session;
the rest hit the free-tier 429 limit. The collector is resumable and idempotent (per-cell
cache), so re-running picks up the remaining gauges when quota allows.

### Ablation (identical station-days, cutoffs read from decision_policy.json)

| model | AUC | PR | F2 | P | R | missed | Brier | ECE | event recall |
|---|---|---|---|---|---|---|---|---|---|
| locked (56 gauges, 10 inputs) | 0.953 | 0.413 | 0.500 | 0.168 | 0.985 | 0.015 | 0.0418 | 0.0355 | 1.000 |
| subset baseline (12 gauges, 10 inputs) | 0.955 | 0.464 | 0.500 | 0.168 | 0.985 | 0.015 | 0.0414 | 0.0422 | 1.000 |
| subset + upstream (18 inputs) | 0.965 | 0.520 | 0.580 | 0.216 | 1.000 | 0.000 | 0.0401 | 0.0404 | 1.000 |

Holdout window 2022-07-25 to 2024-12-31. 2018 GFD reference on the locked model is
unchanged at 0.877 / 0.439; on the subset rows the three models score 0.993/0.794,
0.989/0.613 and 0.976/0.503 (AUC/PR).

Reading: the upstream features genuinely help - against the same-rows baseline they add
+0.010 AUC, +0.056 PR, better Brier, F2 0.500 to 0.580, and remove the missed flood day.
The promotion gate refuses them for two honest reasons: ECE is 13.8% worse than the locked
model (0.0404 vs 0.0355) and this is a partial backfill (12 of 56 gauges), so no
full-station model can be trained yet. Nothing was promoted; the locked model stands.

## Reservoir / dam telemetry (Task #2): endpoint probe, 2026

Probed with a browser user-agent, 10-15 s timeouts, and no certificate checks disabled.

| endpoint | HTTP | payload | historical depth | verdict |
|---|---|---|---|---|
| `indiawris.gov.in/` (India-WRIS) | 200 | HTML portal | none | **TLS chain does not validate** with a standard CA store; reachable only with verification off, which this project refuses to ship |
| `indiawris.gov.in/geoserver/indiawris/ows` (WFS) | 301 | redirect loop | none | no endpoint |
| `indiawris.gov.in/Dataset/ReservoirDaily` (guessed REST) | TLS error | - | none | no documented API |
| `ffs.india-water.gov.in/` (CWC flood forecast) | 200 | HTML (JS app) | live-only | `/iam/api/*` paths return 404; nothing documented |
| `cwc.gov.in/` | 200 | HTML | none | `/reservoir-level` returns 404 |
| `nwdp.nwic.gov.in/` | 200 (10.6 s) | HTML | none | `/api/reservoir` returns 404 |

**Conclusion: no free, documented, verifiable multi-year daily reservoir feed is available.**
Nothing is scraped, nothing is fabricated, and no level is ever imputed as 0.

What the project does instead:

* `data/reservoir/reservoir_registry.csv` - a *static* registry of 13 major dams (name,
  state, basin, coordinates, published live capacity). Facts, not telemetry.
* `data/reservoir/reservoir_levels.csv` - the manual drop-zone contract; when it holds
  rows they are validated and ingested.
* `reservoir_telemetry.py` - canonical schema (`data/processed/reservoir_telemetry_canonical.csv`),
  `SchemaDriftError` carrying the HTTP status and the missing keys/selectors, idempotent
  upsert on `(reservoir_id, date, source)`, and adapters written against recorded response
  shapes (`tests/fixtures/`). `--probe` records exactly what every source returned today.
* `reservoir_basin_link.py` - links dams to gauges only when the dam's HydroBASINS polygon is
  in the gauge's upstream set *and* the two are within 400 km, so downstream dams and
  adjacent watersheds are excluded (13 dams: 8 linked, 5 excluded with a stated reason).
* `reservoir_features.py` - causal features (`up_res_pct_full_weighted`, `_max`,
  `_delta_3d`, `up_res_outflow_total`, `up_res_outflow_ratio_7d` with a floored denominator,
  `up_res_spill_risk` at 85 %, `up_res_telemetry_available`). With no telemetry the feature
  columns are NaN and availability is 0 - by design, never zeros.

Because only a live snapshot could be obtained even if the portals opened up, there is no
backfill and therefore **no ablation and no promotion**: the locked model is untouched, and
`reservoir_features.csv` is regenerated but not consumed by training yet. Daily accumulation
would start the day a source is actually wired (see the nightly workflow's guarded
reservoir step, which fails into a GitHub issue on schema drift).

## HydroBASINS upstream rainfall backfill: status 2026-12-15

`catchment_rainfall.py --mode basins` weights ERA5 daily rain over each gauge's upstream
watershed (near band 0-150 km, far band 150-400 km, area-weighted, 0.15 degree grid with
per-cell dedupe). The collector is resumable: every grid cell is written and validated on
disk, so a stopped run resumes at the first missing cell.

| measure | value |
|---|---|
| grids cells needed (64 mapped gauges) | 279 |
| cells cached | 163 |
| cells still missing | 116 |
| gauges with complete, validated upstream series | **35 of 62 active** |
| station-days with upstream features | 127,857 (36 parts incl. the retired radial-mode file) |

**Blocked, honestly:** Open-Meteo returned HTTP 429 for every retry window during this run
(`archive-api.open-meteo.com`), so the backfill stopped at 35/62. Nothing was zero-filled:
parts whose near band was entirely missing were deleted rather than shipped as zeros, and
`upstream_features.py` now reports 0.0% null on the near bands of the gauges that do have
data (the far band is NaN for 23 headwater/coastal gauges by design, since they have no
downstream-ward upstream area).

Resume with:

    python backfill_upstream.py --max-requests 40        # stops cleanly on 429
    python upstream_features.py                          # rebuild the feature table

`backfill_upstream.py` reports exact `X/62` progress, treats a batch that stores nothing as
rate limiting (Open-Meteo returns 429 without `Retry-After`), and never writes a station
whose cells are incomplete.


---

## LGD administrative identifiers (Phase 1 probe, 2026-12-15)

The brief for Phase 1 asks for official Local Government Directory codes. Probe results:

| Endpoint | Result |
|---|---|
| `https://lgdirectory.gov.in/` | 200, Liferay/JSF shell page |
| `https://lgdirectory.gov.in/login.htm` | **HTTP 501** (no anonymous session) |
| `https://lgdirectory.gov.in/reportVillagewiseSearch.do` | **HTTP 404** |
| `https://panchayat.gov.in/lgd/` | 200, marketing shell, no data endpoints |
| `https://data.gov.in/catalog/local-government-directory-lgd` | 200, Nuxt SSR page; bulk resources require an API key |
| `https://api.data.gov.in/resource/...?format=json` | **HTTP 400** without `api-key` |

**Conclusion:** LGD bulk data is not obtainable anonymously. Nothing was scraped and **no LGD
code was invented**. What ships instead:

* `import_lgd.py` - validates an LGD export you obtained yourself (column aliases, entity-type
  normalisation, duplicate handling, rename/merge history, India-bbox coordinate check) and
  fails loudly on anything it cannot trust;
* `build_admin_registry.py` - typed registry over GADM with the full required field set, and a
  matcher that reports `exact_name` / `ambiguous` / `unmatched` / `unavailable` instead of
  guessing. With no export present, every `lgd_code` is `null` and every status is
  `unavailable`;
* `data/atlas/lgd_mapping_report.json` - per-entity match status, cross-state name collisions
  and the GADM claim-duplicate merges.

### GADM claim duplicates found

GADM stores disputed districts twice: under the India claim (`IND.*`) and an alternate claim
line (`Z07.*` for Arunachal Pradesh, `Z04.*`/`Z09.*` for Himachal Pradesh, `Z0*` for
Uttarakhand). Nine name groups, ten extra records. The registry merges them onto the `IND.*`
record, unions their sub-districts by name, and records `claim_variants` on the surviving
district, so the administrative total is **654 districts**, not the 664 in the raw GADM layer.

### Licensing consequence

`gadm.org/license.html` states that redistribution and commercial use are not allowed without
prior permission, so the atlas artifacts are now **gitignored** and rebuilt locally
(`data/atlas/README.md`). See `DATA_LICENSES.md` and `data_provenance.json`.
