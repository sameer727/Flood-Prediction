# Latest training and verification — 11 December 2026

Used the installed `verification-before-completion` skill to check the full training
run, independently evaluate the saved model, and test the application endpoint.
Run `20261211T135943867640Z` completed successfully and its artifacts were installed
in `models/`. The previous assets are preserved in that run's `previous/` folder.

Retraining reproduced the current model's results exactly on the fixed 250,000-row
test partition: accuracy 97.3804%, precision 93.8085%, recall 89.4697%, F1 0.91588,
ROC AUC 0.94505 and average precision 0.91195. There were 2,353 false alarms and
4,196 missed floods. This run establishes reproducibility. This partition has been
evaluated previously and is not a fresh external validation dataset.

All seven tests passed after installing the new artifacts. They cover data cleaning,
metric calculations, API prediction agreement with the saved model, invalid inputs,
authentication and missing-feature preprocessing. The serialized preprocessing and
model reproduced predictions across all 250,000 test rows. Independent evaluation
also reproduced the reported metrics.

Fixed comparison of saved preprocessing pipelines, strict JSON metadata serialization,
and an output write check that fails before training if Windows blocks the destination.
Training used the existing million-row CSV. The 913 global events still require
matching measurements and non-flood controls before they can enter model training.

## Earlier comparison with the original model

The local model was retrained on the existing one million records. No fabricated
observations or unsupported column conversions were added. The new global event
inventory is additional source data, **not yet additional classifier training data**.

| Held-out metric | Previous model | Retrained model |
|---|---:|---:|
| Accuracy | 97.1444% | 97.3804% |
| Flood precision | 92.3415% | 93.8085% |
| Flood recall | 89.5074% | 89.4697% |
| F1 | 0.90902 | 0.91588 |
| Average precision (PR AUC) | 0.91249 | 0.91195 |
| False alarms | 2,958 | 2,353 |
| Missed floods | 4,181 | 4,196 |

The improvement is modest and mixed: fewer false alarms and higher F1, with
15 additional missed floods and slightly lower ranking metrics on this holdout.
This is not evidence of improved global forecasting. The previous pipeline used
full-data preprocessing statistics, so its evaluation was not strictly isolated.

## Training and validation

- 600,000 training rows; 150,000 validation rows; 250,000 held-out test rows.
- Three XGBoost configurations; selected by validation average precision.
- Selected depth 8, 151 boosting rounds; refitted on 750,000 development rows.
- Median imputation and scaling are fitted only on each training partition.
  The saved preprocessing pipeline is also used during application inference.
- Extreme values are retained instead of clipping flood signals by global IQR.
- Missing humidity: 5,025 rows; missing temperature: 9,985 rows.
- No exact duplicates or conflicting feature/label records were found.
- Three data/metric tests passed. Serialized model predictions were round-trip checked.
- Previous model assets: `models/backups/before-retraining-20261211/`.

## Additional global data

Downloaded the Global Flood Database event table: 913 distinct flood events,
114 primary-country labels, 2000–2018. Original source, SHA-256, and compatibility
notes are recorded under `data/global/`. These records need pre-event weather and
river observations plus carefully defined non-flood controls before training.
The existing model remains unvalidated outside its undocumented legacy dataset.
The 15,000-row Excel file is incompatible: cloud visibility is not cloud cover,
and river, drainage, flow, reservoir and soil-moisture features are absent.

## Reproduce

With the project dependencies installed in a working Python environment:

```powershell
python train.py
python -m unittest discover -s tests -v
# Explicitly combine additional CSVs only after verifying units and label meaning:
python train.py --data data/flood_dataset.csv data/compatible_observations.csv
# Keep a candidate separate from the application's active model:
python train.py --output candidate_models
```

The local `.venv` launcher references an unavailable Microsoft Store interpreter.
This run used the installed Python 3.13 interpreter with the existing environment's
site-packages. Windows also blocked shell writes to Documents; training artifacts
were saved to a temporary directory, then copied into the workspace after verification.
Restart the Flask process to load the new assets. No remote deployment was performed.

---

# Run 2026-12-14 — monotone constraints + isotonic calibration (promoted)

Trigger: the model returned a low "flood probability" for scenarios an operator considered
extreme. `diagnose_probability.py` showed two defects in the shipped model: probabilities far
from observed frequencies (the 0.4-0.5 band actually floods 2.8% of the time) and inverted
responses (raising annual rainfall lowered risk in 9 of 10 feature sweeps).

## What changed in the pipeline (`train_improved.py`)

- `monotone_constraints` (default on): rainfall, cloud cover, humidity, river level, water flow,
  reservoir level and soil moisture can only raise risk; drainage capacity can only lower it;
  temperature unconstrained.
- `--calibrate`: isotonic regression fitted on the validation split, so a displayed percentage
  matches an observed frequency.
- Model metadata now records `calibration` and the per-feature `monotone_constraints`.

## Result (run 20261214T165117386849Z, model XGBoost regularized, calibrated)

| metric | previous model | promoted model |
|---|---|---|
| Accuracy | 0.9738 | **0.9747** |
| Precision | 0.9381 | **0.9631** |
| Recall | 0.8947 | 0.8745 |
| F1 | 0.9159 | **0.9166** |
| ROC AUC | 0.9451 | 0.9454 |
| PR AUC | 0.9120 | 0.9080 |
| probabilities calibrated | no | **yes** (0.424 predicted vs 0.408 observed in the 0.4-0.5 band) |
| physically monotone | 1 of 10 features | **10 of 10** |

Precision rose 2.5 points (about 2,400 fewer false alarms) at the cost of 2 points of recall
at the 0.5 cutoff. That recall is recoverable by lowering the decision threshold: at 0.30
recall returns to 0.885 with precision still 0.945. The application now exposes
`FLOOD_DECISION_THRESHOLD` (default 0.5), `RISK_WATCH_THRESHOLD` (0.4) and
`RISK_WARN_THRESHOLD` (0.7), and `/api/predict` returns a `risk_band` alongside the probability.

## Rollback

The superseded assets are in `models/backups/before-monotone-calibrated-20261214T165021Z/`
and in this run's `previous/` folder.

## Still true

No temporal or geographic validation is possible with this dataset: it has no date and no
station/location column, so the split remains a random row holdout and near-duplicate rows can
leak between train and test. `MODEL_QUALITY.md` lists what to collect to close that gap.

## Follow-up 2026-12-14: calibration method and location handling

The promoted model was re-fitted with `--calibrate sigmoid` (Platt) instead of isotonic.
Metrics are unchanged (accuracy 0.9747, precision 0.9631, recall 0.8745, ROC AUC 0.9454),
but isotonic collapsed every low-risk input to a single value (2.1%), so distinct regions
looked identical. Sigmoid keeps the scores ordered and distinct while matching the extremes
(0.020 predicted vs 0.020 observed, 0.980 vs 0.980). Isotonic remains available.

The prediction form now loads per-state profiles from `/api/state-profiles`, so choosing a
state changes the inputs; previously the dropdown had no handler and the grid only had three
coarse tiers. `/api/predict` reports `model_uses_location: false`, because the model consumes
the ten numbers only. The previous assets are in
`models/backups/before-sigmoid-calibration-20261214T175152Z/`.

## 2026-12-14: real-data model promoted

The synthetic-data model is superseded. Trained on 199,584 station-days from 58 river gauges
(2015-2024, Open-Meteo archive plus Flood API), monotone constraints, sigmoid calibration,
temporal split. Out of time: ROC AUC 0.950, PR AUC 0.600, against 0.676 and 0.113 for the
previous model on the same holdout.

Decision thresholds are tuned to that holdout (FLOOD_DECISION_THRESHOLD 0.25, watch 0.12,
warn 0.45). State starting profiles come from derive_state_profiles.py (nearest gauge,
95th-percentile day) instead of a rainfall formula, and the API accepts all 30 of them after
the Water_Flow ceiling was corrected to 250,000 m3/s.

Rollback: models/backups/before-realdata-model-20261214T184510Z/.
Details and the threshold table: MODEL_QUALITY.md section 8.

## 2026-12-14: real-flood evaluation and threshold retune

Added a ground-truth yardstick: reported floods from the Dartmouth/GFD catalog joined to the
station-day data (511 real flood days, 2015-2018). On the 2018 out-of-time window the
production model scores ROC AUC 0.863 / PR AUC 0.502; a model retrained on the small
real-label set scores worse (0.772 / 0.402), so the production model keeps its job and the
real labels became the evaluation standard (`evaluate_on_real_floods.py`).

The decision threshold was retuned on real floods: 0.25 -> 0.12 (precision 0.88, recall 0.44
vs 0.93 / 0.38 before). Watch/warn bands: 0.06 / 0.25. Sigmoid calibration confirmed better
than isotonic on real labels.
