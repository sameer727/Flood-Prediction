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
| D1 | Vercel deployment: 919.60 MB -> 280.3 MB measured | DONE pending a hosted build (no credentials here) | this commit |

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
