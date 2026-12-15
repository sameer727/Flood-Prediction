"""Derive per-state decision thresholds and a conformal interval from data.

Two things an operator needs that a single global 0.5 cutoff cannot give:

1. A cutoff per state, because river regimes differ. Two objectives are computed:
   - F2 best (recall weighted twice as heavily as precision)
   - cost best (default: a missed flood costs 10x a false alarm - COST_MISS/COST_FALSE_ALARM)
2. A split-conformal interval, so the app can say "between 71% and 96%" with 90%
   coverage instead of implying the point estimate is exact.

Writes data/dated/decision_policy.json (committed).
"""
import json
import os

import joblib
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')
OUT = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
            'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']
COST_MISS = float(os.environ.get('COST_MISS', '10'))
COST_FALSE_ALARM = float(os.environ.get('COST_FALSE_ALARM', '1'))
COVERAGE = float(os.environ.get('CONFORMAL_COVERAGE', '0.90'))


def thresholds_for(probabilities, labels):
    """Return (f2_cutoff, cost_cutoff, stats at cost_cutoff)."""
    candidates = np.unique(np.round(np.quantile(probabilities, np.linspace(0.05, 0.995, 120)), 4))
    best_f2, best_f2_score = 0.5, -1.0
    best_cost, best_cost_value = 0.5, float('inf')
    for cutoff in candidates:
        selected = probabilities >= cutoff
        tp = int((selected & (labels == 1)).sum())
        fp = int((selected & (labels == 0)).sum())
        fn = int(((~selected) & (labels == 1)).sum())
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f2 = 5 * precision * recall / (4 * precision + recall) if (precision + recall) else 0.0
        cost = COST_MISS * fn + COST_FALSE_ALARM * fp
        if f2 > best_f2_score:
            best_f2, best_f2_score = float(cutoff), f2
        if cost < best_cost_value:
            best_cost, best_cost_value = float(cutoff), cost
    selected = probabilities >= best_cost
    tp = int((selected & (labels == 1)).sum())
    fp = int((selected & (labels == 0)).sum())
    fn = int(((~selected) & (labels == 1)).sum())
    return {
        'f2_cutoff': round(best_f2, 3),
        'cost_cutoff': round(best_cost, 3),
        'precision': round(tp / (tp + fp), 3) if tp + fp else 0.0,
        'recall': round(tp / (tp + fn), 3) if tp + fn else 0.0,
        'rows': int(len(labels)),
        'flood_days': int(labels.sum()),
    }


def main():
    frame = pd.read_csv(DATA, parse_dates=['Date']).sort_values('Date').reset_index(drop=True)
    model = joblib.load(os.path.join(ROOT, 'models', 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(ROOT, 'models', 'scaler.save'))
    frame['probability'] = model.predict_proba(scaler.transform(frame[FEATURES]))[:, 1]

    profiles = json.load(open(PROFILES, encoding='utf-8'))
    references = profiles.get('references', {})
    station_for_state = {state: ref['station'] for state, ref in references.items()
                        if ref.get('station') and not ref.get('skipped')}

    by_station = {}
    for station, group in frame.groupby('Station'):
        by_station[station] = thresholds_for(group['probability'].to_numpy(),
                                             group['Target'].to_numpy())

    states = {}
    for state, station in station_for_state.items():
        stats = by_station.get(station)
        if stats:
            states[state] = dict(stats, via_station=station)

    overall = thresholds_for(frame['probability'].to_numpy(), frame['Target'].to_numpy())

    # Split-conformal interval on the validation slice (60-75% of the timeline).
    total = len(frame)
    validation = frame.iloc[int(total * .60):int(total * .75)]
    residuals = np.abs(validation['Target'].to_numpy() - validation['probability'].to_numpy())
    half_width = float(np.quantile(residuals, COVERAGE))

    payload = {
        'generated_from': 'data/dated/flood_dated.csv (proxy labels)',
        'cost_miss': COST_MISS,
        'cost_false_alarm': COST_FALSE_ALARM,
        'overall': overall,
        'states': states,
        'conformal': {
            'coverage': COVERAGE,
            'half_width': round(half_width, 3),
            'method': 'split conformal on the validation window; interval = probability +/- half_width, clipped to [0, 1]',
        },
    }
    with open(OUT, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2)
    print(f'wrote {OUT}')
    print(f"overall: f2 {overall['f2_cutoff']} cost {overall['cost_cutoff']} "
          f"(P {overall['precision']} R {overall['recall']}) | conformal +/- {half_width:.3f}")
    for state in list(states)[:4]:
        entry = states[state]
        print(f"  {state:<18} cost {entry['cost_cutoff']:<6} f2 {entry['f2_cutoff']:<6} "
              f"P {entry['precision']:<5} R {entry['recall']:<5} via {entry['via_station']}")


if __name__ == '__main__':
    main()
