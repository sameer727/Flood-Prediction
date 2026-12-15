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
| P3 | Hydrologically accurate gauge selection | NOT STARTED | — |
| P4 | Historical flood database expansion (≥100 events) | NOT STARTED | — |
| P5 | Evidence-based flood attribution | NOT STARTED | — |
| P6 | Independent model evaluation on the expanded database | BLOCKED on P4/P5 | — |
| P7 | Atlas interface improvements | PARTIAL (honesty badges shipped in T14) | — |
| P8 | Data licensing and provenance | DONE (`DATA_LICENSES.md`, `data_provenance.json`, GADM artifacts de-tracked) | this commit |
| P9 | Tests and regression protection | CONTINUOUS (234 Python + 4 JS at T14) | — |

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
