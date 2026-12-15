"""Task #5 ablation: does adding the last 6 gauges help, or does it only add harder rows?

Four measurements on identical data, so the only thing that changes is the model and the
station set:

    locked 56-gauge model  x  56-gauge rows   (the baseline we already ship)
    locked 56-gauge model  x  62-gauge rows   (what shipping the new gauges without a retrain does)
    candidate 62-gauge     x  56-gauge rows   (does the retrain regress existing states?)
    candidate 62-gauge     x  62-gauge rows   (the full new model)

Everything is read-only: ``decision_policy.json`` supplies the cutoff, the 2018 GFD fixture
supplies the real-flood labels, and nothing is copied into ``models/`` unless the promotion
gate in :func:`verdict` passes.

Usage:
    python ablation_gauge_expansion.py [--candidate candidate_models/gauge62]
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

import calibration_metrics
import evaluate_on_real_floods as ev

ROOT = os.path.dirname(os.path.abspath(__file__))
DATED = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
GFD_LABELS = os.path.join(ROOT, 'data', 'dated', 'flood_real_labels.csv')
POLICY = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
LOCKED = os.path.join(ROOT, 'models')
OUT = os.path.join(ROOT, 'data', 'dated', 'gauge_expansion_ablation.json')

NEW_STATIONS = ('Gangtok', 'Itanagar', 'Kohima', 'Karnal', 'Kota', 'Kolkata')
HOLDOUT_START = '2022-07-25'
HOLDOUT_END = '2024-12-31'
DEFAULT_CUTOFF = 0.12  # the real-flood-validated operating point, not a tuned one


def load_model(model_dir: str):
    model = joblib.load(os.path.join(model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(model_dir, 'scaler.save'))
    return model, scaler


def predict(model, scaler, frame: pd.DataFrame) -> np.ndarray:
    features = frame[ev.FEATURES]
    return model.predict_proba(scaler.transform(features))[:, 1]


def score(y: np.ndarray, probability: np.ndarray, cutoff: float,
          conformal: float = 0.0) -> Dict[str, Any]:
    selected = probability >= cutoff
    covered = np.abs(probability - y) <= conformal if conformal else None
    return {
        'rows': int(len(y)),
        'flood_days': int(y.sum()),
        'auc': round(float(roc_auc_score(y, probability)), 4) if len(set(y)) > 1 else None,
        'pr_auc': round(float(average_precision_score(y, probability)), 4),
        'f2': round(float(calibration_metrics.f2_score(y, selected)), 4),
        'precision': round(float(selected[y == 1].sum() / max(selected.sum(), 1)), 4),
        'recall': round(float(selected[y == 1].sum() / max(y.sum(), 1)), 4),
        'missed_flood_rate': round(float(calibration_metrics.missed_flood_rate(y, selected)), 4),
        'brier': round(float(calibration_metrics.brier_score(y, probability)), 4),
        'ece': round(float(calibration_metrics.expected_calibration_error(y, probability)), 4),
        'conformal_coverage': round(float(covered.mean()), 4) if covered is not None else None,
        'cutoff': cutoff,
    }


def policy_cutoff(path: str = POLICY) -> tuple[float, float]:
    if not os.path.exists(path):
        return DEFAULT_CUTOFF, 0.0
    with open(path, encoding='utf-8') as handle:
        policy = json.load(handle)
    cutoff = float((policy.get('overall') or {}).get('cost_cutoff') or DEFAULT_CUTOFF)
    conformal = float((policy.get('conformal') or {}).get('half_width') or 0.0)
    return cutoff, conformal


def holdout_frame(dated: pd.DataFrame) -> pd.DataFrame:
    dates = pd.to_datetime(dated['Date'])
    window = (dates >= pd.Timestamp(HOLDOUT_START)) & (dates <= pd.Timestamp(HOLDOUT_END))
    return dated.loc[window].reset_index(drop=True)


def gfd_frame(path: str = GFD_LABELS) -> Optional[pd.DataFrame]:
    """The 2018 GFD yardstick, scored on its last 25% exactly as the shipped script does."""
    if not os.path.exists(path):
        return None
    frame = pd.read_csv(path, parse_dates=['Date']).sort_values('Date')
    return frame.iloc[int(len(frame) * 0.75):].reset_index(drop=True)


def verdict(rows: Sequence[Dict[str, Any]], tolerances: Dict[str, float] | None = None
            ) -> Dict[str, Any]:
    """Promote only if the new model holds existing states, calibration and the 2018 yardstick."""
    tolerances = tolerances or {'auc': 0.002, 'pr': 0.002, 'ece': 1.05, 'gfd_auc': 0.995,
                                'gfd_pr': 0.99}
    by_name = {row['label']: row for row in rows}
    # rankings are cutoff-free, so compare the plain rows; F2/P/R use the deployed 0.12 point
    locked_56 = by_name['locked 56-gauge @ 56-gauge rows']
    cand_56 = by_name['candidate 62-gauge @ 56-gauge rows']
    cand_62 = by_name['candidate 62-gauge @ 62-gauge rows']
    deployed = {row['label']: row for row in rows if row['label'].endswith('@ cutoff 0.12')}
    locked_56 = {**locked_56, **{k: deployed['locked 56-gauge @ 56-gauge rows @ cutoff 0.12'][k]
                                 for k in ('f2', 'precision', 'recall', 'missed_flood_rate')}}
    cand_56 = {**cand_56, **{k: deployed['candidate 62-gauge @ 56-gauge rows @ cutoff 0.12'][k]
                             for k in ('f2', 'precision', 'recall', 'missed_flood_rate')}}
    locked_gfd = by_name.get('locked 56-gauge @ 2018 GFD')
    cand_gfd = by_name.get('candidate 62-gauge @ 2018 GFD')

    reasons: List[str] = []
    if cand_56['auc'] is not None and locked_56['auc'] is not None:
        if cand_56['auc'] < locked_56['auc'] - tolerances['auc']:
            reasons.append(f"existing-state holdout AUC drops {locked_56['auc']} -> {cand_56['auc']}")
        if cand_56['pr_auc'] < locked_56['pr_auc'] - tolerances['pr']:
            reasons.append(f"existing-state holdout PR drops {locked_56['pr_auc']} -> {cand_56['pr_auc']}")
    if cand_56['ece'] > locked_56['ece'] * tolerances['ece']:
        reasons.append(f"calibration degrades on the identical rows: ECE "
                       f"{locked_56['ece']} -> {cand_56['ece']}")
    if locked_gfd and cand_gfd:
        if cand_gfd['auc'] is not None and cand_gfd['auc'] < locked_gfd['auc'] * tolerances['gfd_auc']:
            reasons.append(f"2018 GFD AUC drops {locked_gfd['auc']} -> {cand_gfd['auc']}")
        if cand_gfd['pr_auc'] < locked_gfd['pr_auc'] * tolerances['gfd_pr']:
            reasons.append(f"2018 GFD PR drops {locked_gfd['pr_auc']} -> {cand_gfd['pr_auc']}")
    if cand_62['auc'] is not None and cand_56['auc'] is not None:
        if cand_62['auc'] < cand_56['auc'] - tolerances['auc']:
            reasons.append(f"the 6 new gauges are harder than the rest: full holdout AUC "
                           f"{cand_62['auc']} vs {cand_56['auc']} on the old rows")
    return {'promote': not reasons, 'reasons': reasons,
            'tolerances': tolerances,
            'measured': {'locked_56': locked_56, 'candidate_56': cand_56,
                         'candidate_62': cand_62, 'locked_gfd': locked_gfd,
                         'candidate_gfd': cand_gfd}}


def build(dated_path: str = DATED, candidate_dir: str = os.path.join(
        ROOT, 'candidate_models', 'gauge62'), out_path: str = OUT) -> Dict[str, Any]:
    dated = pd.read_csv(dated_path, parse_dates=['Date'])
    cutoff, conformal = policy_cutoff()
    holdout = holdout_frame(dated)
    baseline_stations = [name for name in holdout['Station'].unique()
                         if name not in NEW_STATIONS]
    old_rows = holdout[holdout['Station'].isin(baseline_stations)].reset_index(drop=True)
    all_rows = holdout
    gfd = gfd_frame()

    locked_model, locked_scaler = load_model(LOCKED)
    candidate_model, candidate_scaler = load_model(candidate_dir)

    rows: List[Dict[str, Any]] = []
    for label, model, scaler, frame in (
            ('locked 56-gauge @ 56-gauge rows', locked_model, locked_scaler, old_rows),
            ('locked 56-gauge @ 62-gauge rows', locked_model, locked_scaler, all_rows),
            ('candidate 62-gauge @ 56-gauge rows', candidate_model, candidate_scaler, old_rows),
            ('candidate 62-gauge @ 62-gauge rows', candidate_model, candidate_scaler, all_rows)):
        probability = predict(model, scaler, frame)
        y = frame['Target'].astype(int).to_numpy()
        for point in (cutoff, DEFAULT_CUTOFF):
            suffix = '' if point == cutoff else f' @ cutoff {DEFAULT_CUTOFF:.2f}'
            rows.append({'label': label + suffix,
                         **score(y, probability, point, conformal)})

    if gfd is not None:
        for label, model, scaler in (('locked 56-gauge @ 2018 GFD', locked_model, locked_scaler),
                                     ('candidate 62-gauge @ 2018 GFD', candidate_model,
                                      candidate_scaler)):
            probability = predict(model, scaler, gfd)
            y = gfd['Target'].astype(int).to_numpy()
            entry = {'label': label, **score(y, probability, DEFAULT_CUTOFF, conformal)}
            entry['window'] = f"{gfd.Date.min().date()} to {gfd.Date.max().date()}"
            rows.append(entry)
            rows.append({'label': label + f' @ cutoff {DEFAULT_CUTOFF:.2f}',
                         **score(y, probability, cutoff, conformal),
                         'window': entry['window']})

    # Real reported floods (canonical 2019+ and the strict holdout window) for both models,
    # read-only: thresholds come from the existing decision policy.
    canonical = {}
    for label, model_dir in (('locked', LOCKED), ('candidate', candidate_dir)):
        try:
            canonical[label] = ev.evaluate_canonical(model_dir=model_dir)['windows']
        except Exception as error:  # never hide a scoring failure behind a clean table
            canonical[label] = {'error': f'{type(error).__name__}: {error}'}

    result = {
        'generated_at': pd.Timestamp.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
        'holdout_window': [HOLDOUT_START, HOLDOUT_END],
        'cutoff': cutoff, 'conformal_offset': conformal,
        'stations': {'all': int(all_rows['Station'].nunique()),
                     'baseline': int(old_rows['Station'].nunique()),
                     'new': sorted(set(all_rows['Station'].unique()) - set(baseline_stations))},
        'rows': rows,
        'canonical_real_floods': canonical,
        'verdict': verdict(rows),
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(result, handle, indent=2)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dated', default=DATED)
    parser.add_argument('--candidate', default=os.path.join(ROOT, 'candidate_models', 'gauge62'))
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args(argv)

    result = build(args.dated, args.candidate, args.out)
    header = ('measurement', 'rows', 'AUC', 'PR', 'F2', 'P', 'R', 'missed', 'Brier', 'ECE',
              'cov')
    print('{:<38}{:>7}{:>7}{:>8}{:>7}{:>7}{:>7}{:>8}{:>7}{:>7}{:>7}'.format(*header))
    for row in result['rows']:
        print('{:<38}{:>7}{:>7}{:>8}{:>7}{:>7}{:>7}{:>8}{:>7}{:>7}{:>7}'.format(
            row['label'], row['rows'], f"{row['auc']:.3f}" if row['auc'] else '-',
            f"{row['pr_auc']:.3f}", f"{row['f2']:.3f}", f"{row['precision']:.3f}",
            f"{row['recall']:.3f}", f"{row['missed_flood_rate']:.3f}",
            f"{row['brier']:.4f}", f"{row['ece']:.4f}",
            f"{row['conformal_coverage']:.3f}" if row['conformal_coverage'] else '-'))
    print(f"\ncutoff {result['cutoff']} | conformal +/-{result['conformal_offset']} | "
          f"holdout {result['holdout_window'][0]} to {result['holdout_window'][1]}")
    print(f"stations: {result['stations']['baseline']} baseline + "
          f"{len(result['stations']['new'])} new = {result['stations']['all']}")
    decision = result['verdict']
    print('\nPROMOTE' if decision['promote'] else '\nDO NOT PROMOTE')
    for reason in decision['reasons']:
        print('  - ' + reason)
    print(f"wrote {args.out}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
