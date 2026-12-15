"""Ablation: does upstream watershed rainfall actually help?

Three models are scored on identical station-days, so the comparison isolates the
features rather than the data volume:

1. ``locked``            the shipped leak-free model (10 inputs, trained on all 56 gauges)
2. ``subset_baseline``   same 10 inputs, trained only on the gauges that have upstream rain
3. ``subset_upstream``   the same rows and recipe, plus the 8 HydroBASINS upstream features

Model 2 exists because model 3 only sees a handful of gauges: without it, a drop would be
indistinguishable from "less training data".

Recipe is the Option A pipeline for every variant: fit on the first 60% of the timeline,
calibrate on the next 15%, never touch the last 25%, monotone constraints on the physical
features. Cutoffs come from the shipped ``decision_policy.json`` and are never re-fitted.

Promotion rule (all must hold, otherwise nothing is promoted):
  * model 3 beats model 2 on holdout ROC AUC *and* PR AUC  (the features do something)
  * model 3 is not worse than the locked model on holdout AUC/PR within 0.005
  * model 3 does not degrade Brier or ECE against the locked model by more than 10%
  * the 2018 GFD reference stays at or above ROC AUC 0.870

Usage:
    python ablation_upstream.py [--stations Tezpur Patna ...]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from typing import Any, Dict, List, Optional, Sequence

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

import calibration_metrics
import evaluate_on_real_floods as evaluation
import train_improved
import upstream_features

ROOT = os.path.dirname(os.path.abspath(__file__))
DATED = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
UPSTREAM = os.path.join(ROOT, 'data', 'dated', 'upstream_features.csv')
GFD_FIXTURE = os.path.join(ROOT, 'data', 'dated', 'flood_real_labels.csv')
POLICY = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
WORK = os.path.join(ROOT, 'candidate_models', 'ablation')
REPORT = os.path.join(ROOT, 'data', 'dated', 'upstream_ablation_report.json')

BASE = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
        'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']
BASE_CONSTRAINTS = [1, 1, 1, 1, 0, 1, -1, 1, 1, 1]
GFD_REFERENCE_AUC = 0.870


def load_subset(stations: Optional[Sequence[str]] = None) -> pd.DataFrame:
    """Dated rows for the gauges that have upstream rainfall, with the features joined."""
    dated = pd.read_csv(DATED, parse_dates=['Date'])
    upstream = pd.read_csv(UPSTREAM, parse_dates=['Date'])
    available = sorted(upstream['Station'].unique())
    if stations:
        wanted = {name for name in stations}
        available = [name for name in available if name in wanted]
    frame = dated[dated['Station'].isin(available)].merge(
        upstream, on=['Date', 'Station'], how='left')
    if frame[upstream_features.FEATURES].isna().all(axis=1).any():
        missing = int(frame[upstream_features.FEATURES].isna().all(axis=1).sum())
        raise SystemExit(f'{missing} station-days have no upstream features at all - '
                         'run upstream_features.py over these gauges first')
    return frame.sort_values('Date').reset_index(drop=True)


def train_variant(features: List[str], constraints: List[int], frame: pd.DataFrame,
                  output: str) -> str:
    """Train one variant with the locked leak-free recipe via train_improved.main."""
    columns = features + ['Target', 'Date']
    path = os.path.join(WORK, f"{os.path.basename(output)}.csv")
    os.makedirs(WORK, exist_ok=True)
    frame[columns].to_csv(path, index=False)
    train_improved.FEATURES = features
    train_improved.MONOTONE_CONSTRAINTS = constraints
    argv = sys.argv
    try:
        sys.argv = ['train_improved', '--data', path, '--output', output,
                    '--calibrate', '--keep-duplicates', '--temporal-split']
        train_improved.main()
    finally:
        sys.argv = argv
    return output


def probabilities(model_dir: str, frame: pd.DataFrame,
                  fallback: Sequence[str] = BASE) -> np.ndarray:
    model = joblib.load(os.path.join(model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(model_dir, 'scaler.save'))
    columns = list(getattr(model, 'feature_names_in_', fallback))
    return model.predict_proba(scaler.transform(frame[columns]))[:, 1]


def metric_row(labels, probabilities, cutoff: float) -> Dict[str, Any]:
    row = calibration_metrics.summarise(labels, probabilities, cutoff)
    selected = np.asarray(probabilities) >= cutoff
    y = np.asarray(labels)
    tp = int((selected & (y == 1)).sum())
    fp = int((selected & (y == 0)).sum())
    fn = int(((~selected) & (y == 1)).sum())
    row.update({
        'precision': round(tp / (tp + fp), 3) if tp + fp else 0.0,
        'recall': round(tp / (tp + fn), 3) if tp + fn else 0.0,
        'roc_auc': round(float(roc_auc_score(y, probabilities)), 3)
        if len(set(y)) > 1 else None,
        'pr_auc': round(float(average_precision_score(y, probabilities)), 3)
        if len(set(y)) > 1 else None,
    })
    return row


def gfd_2018(frame: pd.DataFrame, probability: np.ndarray, cutoff: float) -> Optional[Dict[str, Any]]:
    """2018 GFD baseline restricted to the same gauges, so the reference stays comparable."""
    fixture = pd.read_csv(GFD_FIXTURE, parse_dates=['Date'])
    fixture = fixture[(fixture['Date'] >= '2018-01-01') & (fixture['Date'] <= '2018-12-31')]
    fixture = fixture[fixture['Station'].isin(frame['Station'].unique())]
    merged = fixture[['Station', 'Date', 'Target']].merge(
        pd.DataFrame({'Station': frame['Station'], 'Date': frame['Date'], 'p': probability}),
        on=['Station', 'Date'], how='inner')
    if not len(merged) or merged['Target'].nunique() < 2:
        return None
    return metric_row(merged['Target'].astype(int).to_numpy(), merged['p'].to_numpy(), cutoff)


def canonical(frame: pd.DataFrame, probability: np.ndarray, policy: Dict[str, Any],
              windows: Dict[str, tuple]) -> Dict[str, Any]:
    """Canonical real floods, matched exactly as the shipped evaluator does."""
    state_stations = evaluation.load_state_stations()
    frame_with_probability = pd.DataFrame({
        'Station': frame['Station'], 'Date': frame['Date'], 'probability': probability})
    out = {}
    for name, (start, end) in windows.items():
        events, _imprecise = evaluation.load_canonical_events(
            evaluation.CANONICAL, start, end, True)
        matched, unmatched = evaluation.match_events_to_station_days(
            events, frame_with_probability, state_stations)
        metrics = evaluation.evaluate_matched(matched, frame_with_probability, policy)
        out[name] = {'metrics': metrics, 'unmatched': len(unmatched),
                     'events_in_window': int(len(events))}
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--stations', nargs='*', default=None)
    parser.add_argument('--report', default=REPORT)
    args = parser.parse_args(argv)

    frame = load_subset(args.stations)
    stations = sorted(frame['Station'].unique())
    policy = evaluation.load_policy(POLICY)
    cutoff = float((policy.get('overall') or {}).get('cost_cutoff') or 0.12)
    print(f'subset: {len(stations)} gauges ({", ".join(stations)}), '
          f'{len(frame):,} station-days, cutoff {cutoff}')

    os.makedirs(WORK, exist_ok=True)
    baseline_dir = train_variant(BASE, BASE_CONSTRAINTS, frame,
                                 os.path.join(WORK, 'subset_baseline'))
    upstream_dir = train_variant(
        BASE + upstream_features.FEATURES,
        BASE_CONSTRAINTS + [1] * len(upstream_features.FEATURES),
        frame, os.path.join(WORK, 'subset_upstream'))

    models = {
        'locked': os.path.join(ROOT, 'models'),
        'subset_baseline': baseline_dir,
        'subset_upstream': upstream_dir,
    }
    windows = {'2019+ canonical': ('2019-01-01', '2024-12-31'),
               'holdout 2022-07-25+': ('2022-07-25', '2024-12-31')}
    results: Dict[str, Any] = {}
    for label, directory in models.items():
        probability = probabilities(directory, frame)
        results[label] = {
            'gfd_2018': gfd_2018(frame, probability, cutoff),
            'canonical': canonical(frame, probability, policy, windows),
        }

    def summarise_row(label: str) -> str:
        holdout = (results[label]['canonical'].get('holdout 2022-07-25+') or {}).get('metrics')
        gfd = results[label]['gfd_2018'] or {}
        cells = [f'{label:<16}']
        if holdout:
            row = holdout['at_global_cutoff']
            cells.append(f"AUC {holdout['roc_auc']:.3f} PR {holdout['pr_auc']:.3f} "
                         f"F2 {row['f2']:.3f} P {row['precision']:.3f} R {row['recall']:.3f} "
                         f"miss {row['missed_flood_rate']:.3f} "
                         f"Brier {row['brier']:.4f} ECE {row['ece']:.4f} "
                         f"eventR {holdout['event_recall']:.3f}")
        else:
            cells.append('holdout: no matched events')
        if gfd:
            cells.append(f"| GFD2018 AUC {gfd['roc_auc']:.3f} PR {gfd['pr_auc']:.3f} "
                         f"Brier {gfd['brier']:.4f} ECE {gfd['ece']:.4f}")
        return ' '.join(cells)

    print('\n' + '=' * 100)
    print('ABLATION (identical station-days for every model; cutoffs read from decision_policy.json)')
    print('=' * 100)
    for label in models:
        print(summarise_row(label))

    locked_holdout = (results['locked']['canonical'].get('holdout 2022-07-25+') or {}).get('metrics')
    base_holdout = (results['subset_baseline']['canonical'].get('holdout 2022-07-25+') or {}).get('metrics')
    up_holdout = (results['subset_upstream']['canonical'].get('holdout 2022-07-25+') or {}).get('metrics')
    gfd_up = results['subset_upstream']['gfd_2018'] or {}

    reasons: List[str] = []
    promote = True
    if not (locked_holdout and base_holdout and up_holdout):
        promote = False
        reasons.append('holdout has no matched events for at least one model')
    else:
        if not (up_holdout['roc_auc'] > base_holdout['roc_auc']
                and up_holdout['pr_auc'] > base_holdout['pr_auc']):
            promote = False
            reasons.append('upstream features do not beat the same-rows baseline on holdout AUC and PR')
        if up_holdout['roc_auc'] < locked_holdout['roc_auc'] - 0.005 or \
                up_holdout['pr_auc'] < locked_holdout['pr_auc'] - 0.005:
            promote = False
            reasons.append('subset-trained model is below the locked model on holdout AUC/PR '
                           '(fewer training gauges, not a feature problem)')
        lock_row, up_row = locked_holdout['at_global_cutoff'], up_holdout['at_global_cutoff']
        if up_row['brier'] > lock_row['brier'] * 1.10 or up_row['ece'] > lock_row['ece'] * 1.10:
            promote = False
            reasons.append('calibration degraded beyond 10% (Brier/ECE)')
        if gfd_up and gfd_up['roc_auc'] and gfd_up['roc_auc'] < GFD_REFERENCE_AUC:
            promote = False
            reasons.append(f'2018 GFD reference fell to {gfd_up["roc_auc"]} '
                           f'(gate {GFD_REFERENCE_AUC})')

    report = {
        'subset_stations': stations,
        'station_days': int(len(frame)),
        'cutoff': cutoff,
        'features': BASE + upstream_features.FEATURES,
        'results': results,
        'promoted': promote,
        'reasons': reasons,
    }
    with open(args.report, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(report, handle, indent=2)

    print('\npromotion: ' + ('PROMOTE' if promote else 'DO NOT PROMOTE'))
    for reason in reasons:
        print(f'  - {reason}')
    print(f'wrote {args.report}')
    return 0 if promote else 1


if __name__ == '__main__':
    raise SystemExit(main())
