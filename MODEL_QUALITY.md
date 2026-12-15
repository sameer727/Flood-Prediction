# Model Quality: why an extreme situation reads "8% risk", and how to fix it

These measurements were taken with `python diagnose_probability.py` against the model shipped
before 2026-12-14 (archived in `models/backups/before-monotone-calibrated-20261214T165021Z/`)
and the full dataset: 985,040 usable rows, 15.9% flood rate, holdout ROC AUC 0.962.

The promoted model now in `models/` applies both fixes below; its calibration bands match
observed rates to within ~0.02 at every band and all ten features are monotone.
See `TRAINING_REPORT.md` for the before/after table.

## 1. What is actually wrong

**a. The probabilities are not calibrated.** A score is only a percentage if it matches reality:

| predicted band | observed flood rate |
|---|---|
| 0.3 – 0.4 | 4.2% |
| 0.4 – 0.5 | 2.8% |
| 0.5 – 0.6 | 5.8% |
| 0.7 – 0.8 | 36.0% |
| 0.9 – 1.0 | 98.0% |

The model is effectively a switch: it is either near 0 or near 1, with a thin, badly
calibrated middle. So "8% risk" in the UI does not mean 8 in 100 - it means "the model
placed this row in its near-zero region", and the real observed rate for that region is 1.3%.

**b. The response to hazards is not monotone.** Holding every other feature at the median
and raising one hazard should increase risk. It did not:

| feature | response | verdict |
|---|---|---|
| Annual Rainfall | 9.7% → 3.5% | more rain **lowered** risk |
| Seasonal Rainfall | 9.7% → 18.3% | rises, but not steadily |
| River Water Level | 9.1% → 5.9% | higher river **lowered** risk |
| Water Flow | 10.2% → 5.2% | higher flow **lowered** risk |
| Soil Moisture | 9.1% → 6.0% | wetter soil **lowered** risk |
| Drainage Capacity | 10.9% → 10.2% | no usable slope |

**c. Threshold choice barely helps.** Missed floods stay at ~4,100 across cutoffs from
0.30 to 0.80, so the recall ceiling comes from the data, not the cutoff.

## 2. Why it happens

1. **No monotonicity prior.** Gradient-boosted trees are free to fit noise, so a split can
   point "more river level ⇒ less risk" in one region of the input space.
2. **Conjunctive rules.** Flood labels in this dataset are driven by combinations
   (rainfall *and* saturation *and* river stage). One feature alone, with the others at the
   median, sits outside that conjunction, so the tree returns the low-risk leaf.
3. **Class imbalance handled by weighting, not by calibration.** `scale_pos_weight` shifts
   scores up; nothing maps them back to real frequencies.
4. **The dataset has no time or location columns.** Only a random row split is possible, so
   neighbouring (near-duplicate) rows leak between train and test and the model is rewarded
   for memorising local structure instead of physical behaviour.

## 3. The fix, cheapest first

### Step 1 — physical monotonicity (already enabled by default)

`train_improved.py` now passes `monotone_constraints` so rainfall, river level, water flow,
reservoir level, soil moisture and cloud cover can only raise risk, drainage capacity can only
lower it, and temperature stays free.

### Step 2 — calibrate the probabilities

`--calibrate` fits an isotonic mapping on the held-out validation split, so a displayed
percentage matches an observed frequency.

### Step 3 — retrain and compare

```bash
python train_improved.py --calibrate            # writes models/ (keeps a backup of the old files)
python diagnose_probability.py                  # check the table below before/after
```

### Verified improvement (40,000-row sample, same features)

| check | shipped model | monotone + calibrated |
|---|---|---|
| calibration, lowest band | predicted 9.1% vs observed 1.3% | predicted 1.9% vs observed 1.9% |
| Annual Rainfall response | 9.7% → 3.5% (inverted) | 2.4% → 3.1% |
| River Water Level response | 9.1% → 5.9% (inverted) | 2.4% → 3.1% |
| Drainage Capacity response | no slope | 2.9% → 1.1% (correct direction) |
| features flagged non-monotone | 9 of 10 | 0 of 10 |
| holdout ROC AUC | 0.962 | 0.952 |

The small AUC drop is the expected price of forbidding physically impossible responses.
A model that is 1% less accurate but monotone and calibrated is far easier to defend.

### Step 4 — pick two thresholds, not one

For early warning, recall matters more than precision, so the diagnostics report an
F2-optimal cutoff (about 0.7 on the current holdout, precision 0.97 / recall 0.89).
Operationally that becomes:

- **watch** at ~0.4 (prepare, verify gauges)
- **warn** at ~0.7 (dispatch alerts)

`/api/predict` returns the raw probability, so the UI can show both bands without
changing the model.

## 4. The real fix: data with time and place

Everything above improves behaviour on this dataset but cannot create skill it never had.
The missing ingredient is rows that carry *when* and *where*:

1. **Gauge levels and discharge** - CWC / state irrigation department stations
   (hourly or daily river stage, warning level, danger level per station).
2. **Rainfall** - IMD gridded rainfall (0.25°, daily) or district rainfall tables.
3. **Labels from events** - flood reports per district and date. `data/global/gfd_events.csv`
   already holds 913 catalogued events; use them as labels, not as training rows.
4. **Station metadata** - elevation, drainage capacity, upstream dam releases.

Then:

- Join on `(station_id, date)` and build features from rolling windows
  (3-day rainfall, 7-day rainfall, rate of river rise, soil moisture lag).
- Split **by time**, never at random: train on all but the last 25% of years, validate on the
  most recent dry season and flood season separately.
- Split **by geography** too: hold out whole basins so the score measures transfer, not memory.
- Report precision/recall per basin and per season, plus lead time (how many hours before
  the peak the warning fired), which is what a disaster cell actually needs.

## 5. What to say about the current model

Until steps 1-4 are done, describe it as a *screening* classifier on a tabular,
provenance-limited dataset. It should not be quoted as a calibrated probability of flooding,
and `TRAINING_REPORT.md` already lists this as a limitation.

## Files

| file | purpose |
|---|---|
| `train_improved.py` | audited training; `--calibrate`, `--no-monotone`, `--output` |
| `diagnose_probability.py` | calibration table, per-feature response, threshold trade-off |
| `models/model_meta.json` | records calibration method and monotone constraints per feature |

## 6. Out-of-time results on real dated data (measured 2026-12-14)

`build_dated_dataset.py` collects daily meteorology (Open-Meteo archive) and modelled river
discharge (Open-Meteo Flood API, GloFAS) for 12 Indian river cities, 2019-2024: 25,236
station-days, 5.3% flood days. The label is a **proxy** - a day counts as a flood day when
modelled discharge reaches that station's 95th percentile - not an observed flood report.

The same pipeline (`--calibrate --keep-duplicates`) was then scored three ways:

| split | ROC AUC | PR AUC | precision @0.5 | recall @0.5 |
|---|---|---|---|---|
| random rows on the bundled dataset | 0.945 | 0.908 | 0.963 | 0.874 |
| **temporal** (train to 2022-08, test 2022-08 to 2024-12) | 0.930 | 0.613 | 0.789 | **0.417** |
| **unseen stations** (3 of 12 held out) | 0.961 | 0.504 | 0.489 | 0.700 |

This is the honest number: when the test period is in the future, recall at the default 0.5
cutoff falls to 42%. The 0.97 / 0.89 figures on the bundled dataset come from random row
splitting, where near-identical neighbouring rows appear in both train and test.

### What that means operationally

- Lower the cutoff. On the out-of-time model, 0.30 gives precision 0.634 / recall 0.716,
  against 0.876 / 0.468 at 0.50. The F2-optimal point (recall weighted 2x) is about 0.08
  with precision 0.395 / recall 0.946.
- A single global cutoff is weak across stations; per-station or per-basin thresholds fit the
  data much better because river regimes differ.
- The dominant remaining error source is the label and the missing features, not the model
  family: drainage inventory, upstream dam releases and gauge stage are absent.

### Reproduce

```bash
python build_dated_dataset.py --start 2019-01-01 --end 2024-12-31
python train_improved.py --data data/dated/flood_dated.csv --output candidate_models \
    --calibrate --keep-duplicates --temporal-split
python train_improved.py --data data/dated/flood_dated.csv --output candidate_models_group \
    --calibrate --keep-duplicates --group-column Station
python diagnose_probability.py --data data/dated/flood_dated.csv --model-dir candidate_models
```

The production model in `models/` was **not** replaced by these candidate runs: they train on a
proxy label and are meant to prove the methodology, not to ship.

## 7. Why every location used to give the same prediction

Two independent causes, both fixed on 2026-12-14.

**a. The model has no location input.** It consumes ten numbers; `State` reached only the
rainfall baseline, the deviation category and the emergency contacts. Two states with the same
numbers therefore produced the same probability - by design, not by bug. `/api/predict` now
reports `model_uses_location: false` so this cannot be misread, and `/api/state-profiles`
returns the regional values the form should start from.

**b. The form never applied the state anyway.** The `State` dropdown had no `change` handler, and
the quick-select grid only carried three coarse tiers, so every state in a tier produced
identical inputs. Selecting Assam and then Kerala left the numbers untouched. The dropdown and
the grid now load one server-side profile table (`STATE_CLIMATE_PROFILES`, derived from each
state's rainfall normal) and fill all ten fields, so the region genuinely reaches the model.
Measured through the browser: Assam 97.9%, West Bengal 2.8%, Rajasthan 2.2%.

**c. Isotonic calibration hid the remaining differences.** Isotonic regression is a step
function: it mapped every low-risk input to exactly 2.1%, which looked like "same answer for
everything". `--calibrate` now defaults to `sigmoid` (Platt), which is smooth and keeps distinct
inputs distinct, while `--calibrate isotonic` remains available for sharper banding.

Trade-off, measured on the holdout: isotonic matched observed rates to ~0.02 at every band;
sigmoid matches the extremes exactly (0.020 vs 0.020, 0.980 vs 0.980) and is slightly optimistic
in the middle (0.246 predicted vs 0.149 observed in the 0.2-0.3 band). Distinct, ordered scores
were worth that.

**Reproducibility fix:** the map/GPS auto-fill added `Math.random()` to river level, drainage,
water flow, reservoir and soil moisture, so the same pin produced different inputs (and a
different probability) on every click. It is now a hash of the coordinate, so a location always
yields the same values.

Model accuracy is unchanged by all of this: accuracy 0.9747, precision 0.9631, recall 0.8745,
ROC AUC 0.9454.

## 8. The promoted real-data model (2026-12-14)

The synthetic training data produced a near step function: 23 of 30 state profiles scored
between 2.2% and 3.5%, which is what "every location gives the same prediction" looked like.
No amount of calibration fixes a model whose inputs barely move the score, so the model was
rebuilt on collected station data.

### Data

| item | value |
|---|---|
| source | Open-Meteo archive (ERA5 daily meteorology) + Open-Meteo Flood API (GloFAS discharge) |
| stations | 58 river gauges across India and the monsoon-belt neighbours, 32 basins |
| period | 2015-03-31 to 2024-12-31 |
| rows | 199,584 station-days |
| label | discharge at or above that station's own 95th percentile (proxy, 5.2% of days) |

Features are the ten the app already uses: 365-day and 90-day rainfall sums, cloud cover,
humidity, temperature, a rating-curve stage proxy, drainage capacity (constant, no public
inventory), discharge, a reservoir-fullness proxy and soil moisture.

### Model and out-of-time results

XGBoost with the physical monotone constraints, sigmoid calibration, split by date
(train to 2021-02-05, validation to 2022-07-24, test to 2024-12-31):

| model | ROC AUC | PR AUC |
|---|---|---|
| previous synthetic model on this holdout | 0.676 | 0.113 |
| promoted station-data model | 0.950 | 0.600 |

Threshold trade-off on the 49,896-row out-of-time holdout:

| cutoff | precision | recall | missed flood days |
|---|---|---|---|
| 0.15 | 0.577 | 0.556 | 1,360 |
| 0.25 | 0.634 | 0.484 | 1,579 |
| 0.50 | 0.709 | 0.363 | 1,951 |
| 0.036 (F2 optimum) | 0.384 | 0.768 | 707 |

Production defaults: FLOOD_DECISION_THRESHOLD=0.25, RISK_WATCH_THRESHOLD=0.12,
RISK_WARN_THRESHOLD=0.45.

### State profiles are now measured, not invented

`derive_state_profiles.py` finds the gauge nearest each state centroid (maximum 350 km) and
takes that station's 95th-percentile day as the form's starting values, clamped to the same
bounds the API validates. All 30 states are covered. Across the 30 profiles the model now
returns 26 distinct probabilities: Punjab 1.4%, Sikkim 19.7%, Arunachal Pradesh 30.2%,
Assam 93.3%, Mizoram 98.8% (measured through the browser).

### Also fixed here

- `Water_Flow` was capped at 10,000 m3/s, which rejected the Brahmaputra's real ~33,000 m3/s,
  so the app refused its own profile. The bound is now 250,000 in the API, the browser
  validation and the slider.
- `data/dated/state_profiles.json` is committed so a fresh checkout gets the measured
  profiles; the 40 MB CSV and the per-station parts stay ignored and rebuildable.

### Reproduce

```bash
python build_dated_dataset.py --start 2015-01-01 --end 2024-12-31   # resumable, rate-limit aware
python derive_state_profiles.py --quantile 0.95 --max-distance-km 350
python train_improved.py --data data/dated/flood_dated.csv --calibrate --keep-duplicates --temporal-split
python diagnose_probability.py --data data/dated/flood_dated.csv
```

### Honest limits

The label is a discharge percentile, not an observed flood report, so scores measure the
methodology rather than damage. Drainage Capacity is a constant because no public drainage
inventory exists, and the river stage is a monotone proxy of discharge rather than measured
metres. Real district flood reports and gauge stage readings remain the next data step.

## 9. Judged on real floods (2026-12-14)

The discharge-percentile label is a proxy, so the project now also carries a real ground-truth
yardstick: reported flood events from the Dartmouth Flood Observatory / GFD catalog
(`data/global/gfd_events.csv`, 913 events, coverage to 2018-12). Station-days inside a reported
event window (centroid within 150 km of the gauge) are positives; low-discharge days with no
event within 30 days are negatives; everything ambiguous is dropped.

`flood_real_labels.csv`: 11,605 labelled rows (2015-03 to 2018-12), 511 real flood days (4.4%),
reports covering 11 of the 58 gauges.

### What was measured and what it means

On the strictly out-of-time 2018 window (66 reported flood days):

| model | ROC AUC | PR AUC | note |
|---|---|---|---|
| production (trained on 199k station-days, proxy label) | 0.863 | 0.502 | keeps its job |
| model retrained on the real labels (11.6k rows) | 0.772 | 0.402 | too little data to win |
| same, isotonic calibration | 0.720 | 0.274 | sigmoid stays |

Three decisions follow, all shipped:

1. **The production model keeps its job.** The real-label set is too small to train on, but it
   is exactly the right size to *judge* models, so it became the yardstick
   (`evaluate_on_real_floods.py`).
2. **The decision threshold moved to the real-flood optimum**: 0.25 to 0.12, which on real
   2018 floods changes precision 0.93 / recall 0.38 into 0.88 / 0.44 - six more caught flood
   days for two more false alarms. Watch and warn bands moved to 0.06 and 0.25.
3. **Sigmoid calibration stays** (isotonic measured worse on real labels and still collapses
   distinct scores).

`python evaluate_on_real_floods.py` reproduces the table for any model directory.

### The remaining gap, stated plainly

Recall on real floods is 0.44. The binding constraints are the label (event centroids are up to
150 km from the gauge they represent) and the missing hydrological memory: the form collects a
single day's state, no 3-day rainfall, no rate of rise, no antecedent wetness. The next real
jump is to add those inputs to the form and the model together, plus district-level flood
reports for 2019 onward to extend the labelled window.

## 10. Hydrological memory: measured, honest outcome (2026-12-14)

Floods depend on the recent past, so three memory features were built into the collector and
tested against the real-flood yardstick (the 59,726-row labelled fixture, 511 reported flood
days, out-of-time 2018 window):

| variant | real-flood ROC AUC | real-flood PR AUC | at ~42 alerts |
|---|---|---|---|
| production (10 features) | 0.881 | 0.441 | precision 0.667 / recall 0.424 |
| + Rain 3 Days, Rain 7 Days, Stage Rise 24h (raw) | 0.903 | 0.420 | precision 0.533 / recall 0.364 |
| same with memory features zeroed | 0.884 | 0.389 | - |
| + climate-relative ratios (rain vs the gauge's own normal) | 0.906 | 0.429 | precision 0.548 / recall 0.348 |

Reading: memory features genuinely improve **ranking** (AUC 0.881 to 0.903-0.906; zeroing them
inside the same model drops 0.903 to 0.884, so the signal is real), but they do not improve the
**operating point** the app needs - at a matched alert budget the production model keeps
precision 0.667 vs 0.533-0.548. The precision ceiling is set by the labels (event centroids up
to 150 km from the gauge they represent) and by the single-day form, not by missing features
alone. The production model therefore stays on its ten inputs; nothing was promoted.

What ships anyway (research assets, zero risk):

- `build_dated_dataset.py` builds the memory features (raw and climate-relative ratios) into
  every rebuild of the station-day dataset, ready for a future model trained on better labels.
- `flood_dated_ratio.csv` variant kept locally (ignored by git).
- `evaluate_on_real_floods.py` label rebuild fixed (date arithmetic) and re-ran on the bigger
  fixture; `flood_real_labels.csv` is now 59,726 rows (was 11,605) with the same 511 flood days,
  making the yardstick harder and fairer. Production re-measured on it: AUC 0.881 / PR 0.441.

The next lever that can actually move alert precision: district-level flood reports for 2019
onward (extends the labelled window past the GFD 2018 cutoff), or per-district event centroids
tighter than 150 km.

## 11. Extending the labelled window past 2018 (provisional labels)

The GFD/Dartmouth catalog ends 2018-12-05, which capped every measurement at one
evaluation year. `data/global/flood_events_curated.csv` adds 15 hand-compiled
2019-2024 events (Kerala 2019, Assam 2020/2022/2023/2024, Hyderabad 2020, Chamoli
2021, Bengaluru 2022, Himachal 2023, Sikkim GLOF 2023, Wayanad 2024, Vijayawada
2024, and others). They are compiled from public reporting and are PROVISIONAL -
verify the dates before quoting a score as final.

Rebuilding the fixture with `--include-curated` gives 155,489 labelled rows and
1,183 reported flood days (2015-2024) instead of 59,726 rows and 511 days.

Production model scored on it:

| window | rows | flood days | ROC AUC | PR AUC | precision at 0.12 | recall at 0.12 |
|---|---|---|---|---|---|---|
| 2018 (inside the training window) | 16,155 | 66 | 0.884 | 0.440 | 0.569 | 0.439 |
| 2022-2024 (never seen in training) | 47,808 | 382 | 0.973 | 0.412 | 0.358 | 0.539 |

The model holds up out of time: AUC 0.973 on three years it never saw, with recall
above the 2018 figure. PR AUC is lower only because the 2022-2024 base rate is
higher (0.8% vs 0.4% of rows), so read PR against the base rate, not across windows.

This is now the yardstick to judge future model work on, and the reason the next
lever is label quality: precision at 0.12 is 0.36 on recent years, and part of that
is any flood event within 150 km of a gauge being counted as that gauge flooding.

## 12. Data adapters added for the missing drivers

- Catchment rainfall (`catchment_rainfall.py`): samples a cross of five points
  around each gauge and writes the areal mean. Measured on the 6 pilot gauges
  (21,384 joined station-days, 1,110 flood days), areal rainfall separates flood
  days slightly better than point rainfall at every window:

  | window | point AUC | areal AUC |
  |---|---|---|
  | 1 day | 0.833 | 0.844 |
  | 3 days | 0.881 | 0.884 |
  | 7 days | 0.897 | 0.900 |

  A real but modest gain, and a useful independent check on the GloFAS layer. The
  collector is resumable (`--stations N`), so the full 56 gauges can be filled in
  over a few runs when the rate limit allows.
- Reservoir levels (`reservoir_feed.py`, `GET /api/reservoir-status`): reads a
  local file of dam levels and bands it (below 60% normal, 60-85% watch, 85%+ warn,
  documented heuristic). There is no free stable India-WRIS API, so the app states
  plainly that the feed is absent instead of guessing a level.
- Real gauge stage: still blocked - the CWC flood-forecast site is a JavaScript
  application with no documented endpoint. River Water Level remains a rating-curve
  proxy until that changes.

## 13. Sequence features: measured, tied, not promoted

build_sequence_features.py adds explicit lags (Water Flow Lag1..7 as log1p, River
Water Level Lag1..3, Soil Moisture Lag1/3) on top of the ten production inputs,
and train_sequence.py trains the same regularized+sigmoid pipeline on them.

On the real-flood yardstick (GFD-only 2018 out-of-time window, same rows for both
models):

| model | ROC AUC | PR AUC | precision at 0.12 | recall at 0.12 |
|---|---|---|---|---|
| production (10 inputs) | 0.881 | 0.441 | 0.569 | 0.439 |
| + explicit lags (22 inputs) | 0.880 | 0.442 | 0.571 | 0.424 |

A tie. The trailing sums (Rain 3 Days, Rain 7 Days, Stage Rise 24h) plus the
GloFAS-conditioned river level already carry the recent-history signal; explicit
day-level lags add nothing measurable on classical trees. Kept as
`candidate_models/sequence/` and the generator stays in the repo - a genuine
recurrent model (LSTM/TCN over 30-day windows) is the next step and needs torch.

## 14. Model report and honest dashboards

`build_model_report.py` writes data/dated/model_report.json (active model,
dataset size, GFD-only and curated-inclusive real-flood metrics with cutoff
tables, decision policy, data freshness). `/model-performance` renders it and
`/atlas` lists every state's reference gauge with thresholds, cutoff and a
client-side live outlook fetch (one request every 300 ms, within the rate limit).

## 15. Calibration integrity: two leakage paths closed (2026-12-15)

An audit against the strict time-series guardrails found two places where a number
shipped to users had been fitted on rows it should not have seen.

**Leak 1 - calibrator fitted on training rows.** The final model was refitted on the
train+validation window (0-75%) and then sigmoid-calibrated on validation rows it had
just been trained on. Mid-band probabilities therefore looked better than they were.
Fixed: the model is fitted on the training window only (0-60%), calibrated on the
validation window only (60-75%), and the last 25% stays untouched as a test window.

**Leak 2 - thresholds and the conformal width fitted on the whole timeline.** The
per-state F2/cost cutoffs were derived from every row (including the 25% holdout) and
the conformal quantile from rows the deployed model had trained on. Fixed: all cutoffs
and the conformal width are fitted on the validation window only, with the
finite-sample correction `ceil((n+1)*coverage)/n`, and the holdout window is reported
afterwards but never used to choose anything.

Verification of the fix (tests/test_decision_policy.py): permuting the holdout labels
and re-running the policy builder must leave the cutoffs and the conformal width
byte-identical. It does.

Shipped model promoted to the leak-free variant (backup:
`models/backups/before-leakfree-calibration-20261215T054457Z/`) because the leak never
closes while the deployed model has seen the validation window it is calibrated on.

Real-flood yardstick, curated fixture, out-of-time 2022-2024 (1,183 flood days):

| model | ROC AUC | PR AUC | precision at 0.15 | recall at 0.15 |
|---|---|---|---|---|
| previous (calibrated in-sample) | 0.975 | 0.416 | 0.339 | 0.567 |
| leak-free (shipped) | 0.972 | 0.419 | 0.346 | 0.581 |

Ranking is a tie within noise; the leak-free model is better at the operating point.
GFD-only 2018: AUC 0.877 / PR 0.439 (was 0.881 / 0.441).

Now reported for the first time, on data nothing was fitted to (holdout 2022-07-25 to
2024-12-31, 47,808 rows):

| metric | value |
|---|---|
| F2 at the cost cutoff | 0.644 |
| missed-flood rate | 16.6% |
| Brier score | 0.0391 |
| expected calibration error | 0.0184 |
| conformal coverage (nominal 90%) | 86.9% |

The gap between validation ECE 0.0039 and holdout ECE 0.0184 is real calibration
drift, and it is what the leakage had been hiding. Conformal coverage sits at 86.9%
against the 90% claim: with 0/1 labels the residual distribution is coarse, so the
achievable width is quantised - the honest number is reported rather than widened
until it looks right.

23 of 30 states now have their own supported cutoff (at least 60 validation rows and
8 flood days); the other seven fall back to the global cutoff instead of shipping a
cutoff fitted on a handful of points.


## 16. Per-state calibration: built, measured on real floods, refused (2026-12-15)

`regional_calibrator.py` implements the hierarchical calibrator: a global Platt scaling on
the base tree scores plus per-state curves in three tiers (isotonic for >= 30 validation
positives and >= 300 rows, Platt for >= 15, global fallback below that or whenever the
local curve loses). Probabilities are clipped to [1e-4, 1 - 1e-4].

Zero-leakage design: the base model is the shipped one (trained on the first 60% of the
timeline). Every calibrator is fitted on the 60-75% validation window. Type selection uses
a chronological half-split *inside* that window - the first half fits each candidate, the
second half scores it - so selection never sees the holdout, and no candidate is scored on
rows it was fitted to. The chosen family is then refitted on the full validation window.

Tiers selected on the real data: 1 isotonic (Gujarat), 5 Platt (Andhra Pradesh, Goa,
Madhya Pradesh, Maharashtra, Uttarakhand), 19 global fallback.

| holdout (75-100%) | Brier | ECE | ROC AUC | PR AUC | mid-band ECE [0.10,0.70] |
|---|---|---|---|---|---|
| locked global sigmoid | 0.03914 | 0.01836 | 0.9489 | 0.5927 | 0.13258 |
| hierarchical per-state | 0.03784 | 0.01582 | 0.9338 | 0.5783 | 0.10670 |

On the proxy holdout it looks like a clean win: Brier and ECE both improve, and mid-band
optimism drops 20%. Against real reported floods it falls apart:

| benchmark | ROC AUC | PR AUC | Brier | ECE |
|---|---|---|---|---|
| 2018 GFD | 0.880 -> 0.904 | 0.438 -> 0.376 | 0.00282 -> 0.00304 | 0.01099 -> 0.01078 |
| canonical 2019+ | 0.932 -> 0.921 | 0.138 -> 0.094 | 0.02740 -> 0.03930 | 0.03910 -> 0.05230 |
| canonical holdout 2022-07-25+ | 0.954 -> 0.952 | 0.226 -> 0.199 | 0.03010 -> 0.03480 | 0.03510 -> 0.04350 |

Verdict: NOT PROMOTED. Three independent reasons, all recorded in
`models/regional_calibrator_report.json`:

1. Pooled holdout ROC AUC falls 0.949 -> 0.934. A per-state map is monotone inside its
   state, but not across states, so cross-state ranking degrades. The app, the atlas and
   the canonical evaluator all rank across states.
2. The 2018 GFD reference breaks: PR 0.438 -> 0.376, below the 0.435 gate, even though
   AUC rises.
3. Canonical 2019+ loses both ranking and calibration (PR 0.138 -> 0.094, Brier 0.027 -> 0.039).

Why: the per-state curves learn the monsoon behaviour of their own validation years and do
not carry to 2022-2024. States that drifted on holdout: Andhra Pradesh (Brier 0.0557 ->
0.0566, ECE 0.0440 -> 0.0493), Madhya Pradesh (0.0426 -> 0.0450, 0.0264 -> 0.0368) and
Uttarakhand (Brier improved 0.0341 -> 0.0325 but ECE worsened 0.0219 -> 0.0292). Gujarat's
isotonic curve was the notable winner (Brier 0.0551 -> 0.0339, ECE 0.0480 -> 0.0226) and
Maharashtra/Goa improved slightly - three improved, three degraded.

The artifact stays in the repository with `promoted: false`; `app.py` loads it only when
that flag is true, so serving continues on the locked global sigmoid (verified: the
inference path is the identity function while the flag is false). The module and this
diagnostic are kept so the idea can be revisited when the holdout covers more monsoon
seasons and the gauge backfill is complete.
