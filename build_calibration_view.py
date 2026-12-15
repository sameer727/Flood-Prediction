"""Compute the calibration reliability view the dashboard shows.

Nothing is trained here: the shipped model is loaded, scored on the untouched holdout
window (75-100% of the timeline), and the labels/probabilities are binned so an operator can
see whether "40% chance" really means 40%. The output is a committed artifact
(`data/dated/calibration_reliability.json`) so the dashboard never has to run inference on a
page load.

Two columns of context are written next to the curve because they answer different questions:

* ``proxy`` - the discharge-percentile label the model was trained on (thousands of rows);
* ``reported`` - real reported floods only, which is what the top-line yardstick cards use.

Usage:
    python build_calibration_view.py
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Any, Dict, List, Optional

import joblib
import numpy as np
import pandas as pd

import calibration_metrics

ROOT = os.path.dirname(os.path.abspath(__file__))
DATED = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
MODEL_DIR = os.path.join(ROOT, 'models')
POLICY = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
OUT = os.path.join(ROOT, 'data', 'dated', 'calibration_reliability.json')
GFD_LABELS = os.path.join(ROOT, 'data', 'dated', 'flood_real_labels.csv')


def holdout_window(policy_path: str = POLICY) -> tuple[str, str]:
    with open(policy_path, encoding='utf-8') as handle:
        policy = json.load(handle)
    window = (policy.get('holdout') or {}).get('window')
    if window and len(window) == 2:
        return str(window[0]), str(window[1])
    return '2022-07-25', '2024-12-31'


def reliability(labels: np.ndarray, probabilities: np.ndarray, bins: int = 10
                ) -> List[Dict[str, Any]]:
    """Binned predicted-vs-observed table via the shared metric implementation."""
    return calibration_metrics.reliability_table(labels, probabilities, bins=bins)


def build(dated_path: str = DATED, model_dir: str = MODEL_DIR, out_path: str = OUT,
          bins: int = 10) -> Dict[str, Any]:
    start, end = holdout_window()
    frame = pd.read_csv(dated_path, parse_dates=['Date'])
    meta_path = os.path.join(model_dir, 'model_meta.json')
    features = None
    if os.path.exists(meta_path):
        with open(meta_path, encoding='utf-8') as handle:
            features = (json.load(handle) or {}).get('features_sequence')
    model = joblib.load(os.path.join(model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(model_dir, 'scaler.save'))
    features = features or ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity',
                            'Temperature', 'River Water Level', 'Drainage Capacity',
                            'Water Flow', 'Reservoir Level', 'Soil Moisture']

    window = frame[(frame['Date'] >= pd.Timestamp(start)) & (frame['Date'] <= pd.Timestamp(end))]
    if window.empty:
        raise SystemExit(f'no rows in the holdout window {start}..{end}')
    probability = model.predict_proba(scaler.transform(window[features]))[:, 1]
    labels = window['Target'].astype(int).to_numpy()

    payload: Dict[str, Any] = {
        'generated_from': os.path.relpath(dated_path, ROOT),
        'model_dir': os.path.relpath(model_dir, ROOT),
        'window': [start, end],
        'rows': int(len(window)),
        'flood_days': int(labels.sum()),
        'label_kind': 'discharge proxy (95th percentile), not reported floods',
        'bins': bins,
        'proxy': {
            'reliability': reliability(labels, probability, bins),
            'brier': round(float(calibration_metrics.brier_score(labels, probability)), 4),
            'ece': round(float(calibration_metrics.expected_calibration_error(labels,
                                                                            probability, bins)), 4),
        },
    }

    # Real reported floods are far rarer than proxy flood days, so they get their own
    # (much sparser) curve - shown separately rather than blended into one misleading line.
    if os.path.exists(GFD_LABELS):
        gfd = pd.read_csv(GFD_LABELS, parse_dates=['Date']).sort_values('Date')
        gfd = gfd.iloc[int(len(gfd) * 0.75):]
        if len(gfd) > 100 and gfd['Target'].nunique() > 1:
            gfd_probability = model.predict_proba(scaler.transform(gfd[features]))[:, 1]
            gfd_labels = gfd['Target'].astype(int).to_numpy()
            payload['reported'] = {
                'window': [str(gfd['Date'].min().date()), str(gfd['Date'].max().date())],
                'rows': int(len(gfd)),
                'flood_days': int(gfd_labels.sum()),
                'reliability': reliability(gfd_labels, gfd_probability, bins),
                'brier': round(float(calibration_metrics.brier_score(gfd_labels,
                                                                    gfd_probability)), 4),
                'ece': round(float(calibration_metrics.expected_calibration_error(
                    gfd_labels, gfd_probability, bins)), 4),
            }

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload, handle, indent=2)
    return payload


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dated', default=DATED)
    parser.add_argument('--model-dir', default=MODEL_DIR)
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--bins', type=int, default=10)
    args = parser.parse_args(argv)

    payload = build(args.dated, args.model_dir, args.out, args.bins)
    print(f"wrote {args.out}: holdout {payload['window'][0]}..{payload['window'][1]}, "
          f"{payload['rows']:,} rows")
    proxy = payload['proxy']
    print(f"  proxy labels: Brier {proxy['brier']} ECE {proxy['ece']}")
    for row in proxy['reliability']:
        if row.get('count'):
            print(f"    {row['low']:.1f}-{row['high']:.1f}: "
                  f"predicted {row['predicted']:.3f} | observed {row['observed']:.3f} "
                  f"| n {row['count']:,}")
    if 'reported' in payload:
        print(f"  reported floods: Brier {payload['reported']['brier']} "
              f"ECE {payload['reported']['ece']} on {payload['reported']['flood_days']} days")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
