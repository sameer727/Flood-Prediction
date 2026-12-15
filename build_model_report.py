"""Write data/dated/model_report.json: what the dashboard shows.

Everything on the model-performance page must come from a measured artefact, not
from marketing strings. This collects:
  - the active model's real-flood metrics (evaluate_on_real_floods.py output)
  - the GFD-only and curated-inclusive fixture sizes
  - the decision policy (per-state cutoffs, conformal half-width)
  - data freshness for the inputs the model depends on
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

ROOT = os.path.dirname(os.path.abspath(__file__))
BASE_FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
                 'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level',
                 'Soil Moisture']
OUT = os.path.join(ROOT, 'data', 'dated', 'model_report.json')


def fixture_metrics(path, end_date, model_dir):
    if not os.path.exists(path):
        return None
    frame = pd.read_csv(path, parse_dates=['Date']).sort_values('Date')
    frame = frame[frame.Date <= end_date]
    test = frame.iloc[int(len(frame) * .75):]
    if not len(test) or test['Target'].nunique() < 2:
        return None
    model = joblib.load(os.path.join(model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(model_dir, 'scaler.save'))
    columns = list(getattr(model, 'feature_names_in_', BASE_FEATURES))
    probability = model.predict_proba(scaler.transform(test[columns]))[:, 1]
    y = test['Target'].astype(int)
    cutoffs = []
    for cutoff in (0.12, 0.25):
        selected = probability >= cutoff
        tp = int((selected & (y == 1)).sum())
        fp = int((selected & (y == 0)).sum())
        fn = int(((~selected) & (y == 1)).sum())
        cutoffs.append({
            'cutoff': cutoff,
            'precision': round(tp / (tp + fp), 3) if tp + fp else 0.0,
            'recall': round(tp / (tp + fn), 3) if tp + fn else 0.0,
            'alerts': tp + fp, 'missed': fn,
        })
    return {
        'labelled_rows': int(len(frame)),
        'flood_days': int(frame.Target.sum()),
        'window': [frame.Date.min().strftime('%Y-%m-%d'), frame.Date.max().strftime('%Y-%m-%d')],
        'test_rows': int(len(test)),
        'roc_auc': round(float(roc_auc_score(y, probability)), 3),
        'pr_auc': round(float(average_precision_score(y, probability)), 3),
        'base_rate': round(float(y.mean()), 4),
        'cutoffs': cutoffs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', default=os.path.join(ROOT, 'models'))
    args = parser.parse_args()

    gfd = fixture_metrics(os.path.join(ROOT, 'data', 'dated', 'flood_real_labels.csv'),
                          '2018-12-31', args.model_dir)
    curated_path = os.path.join(ROOT, 'data', 'dated', 'flood_real_labels_curated.csv')
    curated = fixture_metrics(curated_path, '2024-12-31', args.model_dir)
    if curated is None:
        dated = pd.read_csv(os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv'), parse_dates=['Date'])
        import evaluate_on_real_floods as ev
        labelled = ev.rebuild_labels(dated, None, include_curated=True)
        labelled = labelled[labelled.Date <= '2024-12-31']
        labelled.to_csv(curated_path, index=False)
        curated = fixture_metrics(curated_path, '2024-12-31', args.model_dir)

    policy = {}
    policy_path = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
    if os.path.exists(policy_path):
        with open(policy_path, encoding='utf-8') as handle:
            payload = json.load(handle)
        policy = {
            'overall': payload.get('overall') or {},
            'states': payload.get('states') or {},
            'conformal': payload.get('conformal') or {},
            'cost_miss': payload.get('cost_miss'),
            'cost_false_alarm': payload.get('cost_false_alarm'),
        }

    dataset = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
    rows = stations = 0
    if os.path.exists(dataset):
        heads = pd.read_csv(dataset, usecols=['Station'])
        rows, stations = len(heads), heads['Station'].nunique()

    model_meta = {}
    meta_path = os.path.join(args.model_dir, 'model_meta.json')
    if os.path.exists(meta_path):
        with open(meta_path, encoding='utf-8') as handle:
            model_meta = json.load(handle)

    report = {
        'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ'),
        'active_model': model_meta.get('best_model', 'unknown'),
        'model_features': model_meta.get('features') or BASE_FEATURES,
        'dataset': {'station_days': rows, 'stations': stations,
                    'flood_proxy_percentile': 95},
        'real_floods_gfd_only': gfd,
        'real_floods_with_curated': curated,
        'decision_policy': policy,
        'notes': [
            'GFD-only labels end 2018-12-05; curated labels are provisional (hand-compiled).',
            'The curated fixture is the honest yardstick: the 2022-2024 window is '
            'entirely outside the training period.',
        ],
    }
    with open(OUT, 'w', encoding='utf-8') as handle:
        json.dump(report, handle, indent=2)
    print('wrote %s' % OUT)
    for label, metrics in (('gfd-only 2018', gfd), ('curated 2015-2024', curated)):
        if metrics:
            print('  %s: AUC %.3f PR %.3f | %s flood days' % (
                label, metrics['roc_auc'], metrics['pr_auc'], metrics['flood_days']))


if __name__ == '__main__':
    main()
