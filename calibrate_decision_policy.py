"""Derive per-state decision thresholds and a conformal interval from data.

Two things an operator needs that a single global cutoff cannot give:

1. A cutoff per state, because river regimes differ. Two objectives are computed:
   - F2 best (recall weighted twice as heavily as precision)
   - cost best (default: a missed flood costs 10x a false alarm - COST_MISS/COST_FALSE_ALARM)
2. A split-conformal interval, so the app can say "between 71% and 96%" with 90%
   coverage instead of implying the point estimate is exact.

Leakage rule (guardrail): every cutoff and the conformal quantile are fitted on the
VALIDATION window only (rows 60-75% of the timeline). The last 25% is a held-out
test window: it is never used to choose anything, only reported afterwards so the
policy's real behaviour is visible.

Writes data/dated/decision_policy.json (committed).
"""
import json
import os

import joblib
import numpy as np
import pandas as pd

import calibration_metrics

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')
OUT = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
            'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']
COST_MISS = float(os.environ.get('COST_MISS', '10'))
COST_FALSE_ALARM = float(os.environ.get('COST_FALSE_ALARM', '1'))
COVERAGE = float(os.environ.get('CONFORMAL_COVERAGE', '0.90'))

# Chronological split fractions, identical to train_improved.py --temporal-split.
TRAIN_END = 0.60
VALIDATION_END = 0.75


MAX_STATE_CUTOFF = 0.50


def thresholds_for(probabilities, labels, min_positives=8, min_rows=60):
    """Return the F2 and cost cutoffs plus calibration metrics for these rows.

    A group with too few rows or flood days cannot support its own cutoff; it is
    reported as unsupported so the caller can fall back instead of shipping a
    cutoff fitted on a handful of points.
    """
    probabilities = np.asarray(probabilities, dtype=float)
    labels = np.asarray(labels, dtype=int)
    positives = int(labels.sum())
    if len(labels) < min_rows or positives < min_positives:
        return {'supported': False, 'rows': int(len(labels)), 'flood_days': positives}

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

    def stats_at(cutoff):
        selected = probabilities >= cutoff
        tp = int((selected & (labels == 1)).sum())
        fp = int((selected & (labels == 0)).sum())
        fn = int(((~selected) & (labels == 1)).sum())
        return {
            'precision': round(tp / (tp + fp), 3) if tp + fp else 0.0,
            'recall': round(tp / (tp + fn), 3) if tp + fn else 0.0,
            'missed_flood_rate': round(fn / positives, 3),
        }

    return {
        'supported': True,
        'f2_cutoff': round(best_f2, 3),
        'cost_cutoff': round(best_cost, 3),
        **stats_at(best_cost),
        'brier': round(calibration_metrics.brier_score(labels, probabilities), 4),
        'ece': round(calibration_metrics.expected_calibration_error(labels, probabilities), 4),
        'rows': int(len(labels)),
        'flood_days': positives,
    }


def split_windows(frame):
    """Chronological train / validation / test slices, same fractions as training."""
    total = len(frame)
    return (frame.iloc[:int(total * TRAIN_END)],
            frame.iloc[int(total * TRAIN_END):int(total * VALIDATION_END)],
            frame.iloc[int(total * VALIDATION_END):])


def build_policy(frame, probabilities, station_for_state, coverage=COVERAGE):
    """Fit cutoffs and the conformal width on the validation window only.

    `frame` must carry Date, Station and Target; `probabilities` aligns with it.
    The test window is scored afterwards and returned under 'holdout' so the
    policy's real behaviour is visible without being used for fitting.
    """
    scored = frame.copy()
    scored['probability'] = np.asarray(probabilities, dtype=float)
    scored = scored.sort_values('Date').reset_index(drop=True)
    _train, validation, test = split_windows(scored)

    by_station = {}
    for station, group in validation.groupby('Station'):
        by_station[station] = thresholds_for(group['probability'].to_numpy(),
                                             group['Target'].to_numpy())

    overall = thresholds_for(validation['probability'].to_numpy(),
                             validation['Target'].to_numpy())

    states = {}
    for state, station in station_for_state.items():
        stats = by_station.get(station)
        if not (stats and stats.get('supported')):
            continue
        entry = dict(stats, via_station=station)
        if entry['cost_cutoff'] > MAX_STATE_CUTOFF:
            # Fitted on a handful of validation flood days in a state with its own monsoon
            # regime (Gangtok: 35 positives -> 0.903). Shipping it would silence every alert
            # in that state, so keep the state supported and fall back to the overall cut.
            entry['fitted_cutoff'] = entry['cost_cutoff']
            entry['cost_cutoff'] = round(float(overall['cost_cutoff']), 3)
            entry['cutoff_source'] = ('overall fallback: per-state cutoff '
                                      f"{entry['fitted_cutoff']} exceeded {MAX_STATE_CUTOFF}")
        else:
            entry['cutoff_source'] = 'state'
        states[state] = entry

    residuals = np.abs(validation['Target'].to_numpy() - validation['probability'].to_numpy())
    # Split-conformal finite-sample correction: use the ceil((n+1)*coverage)/n
    # quantile instead of the plain one, so the 90% claim holds rather than
    # under-covering on unseen rows.
    count = len(residuals)
    level = min(1.0, np.ceil((count + 1) * coverage) / count)
    half_width = float(np.quantile(residuals, level))

    holdout = {}
    if len(test) and test['Target'].nunique() > 1:
        cutoff = overall.get('cost_cutoff', 0.5)
        row = calibration_metrics.summarise(test['Target'].to_numpy(),
                                            test['probability'].to_numpy(), cutoff)
        coverage_hits = int((np.abs(test['Target'].to_numpy() - test['probability'].to_numpy())
                             <= half_width).sum())
        holdout = {
            'rows': int(len(test)),
            'flood_days': int(test['Target'].sum()),
            'window': [str(test['Date'].min().date()), str(test['Date'].max().date())],
            'at_cutoff': row,
            'conformal_empirical_coverage': round(coverage_hits / len(test), 4),
        }
    return overall, states, half_width, holdout


def main():
    frame = pd.read_csv(DATA, parse_dates=['Date']).sort_values('Date').reset_index(drop=True)
    model = joblib.load(os.path.join(ROOT, 'models', 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(ROOT, 'models', 'scaler.save'))
    probabilities = model.predict_proba(scaler.transform(frame[FEATURES]))[:, 1]

    profiles = json.load(open(PROFILES, encoding='utf-8'))
    references = profiles.get('references', {})
    # Only states with an in-state gauge may carry a cutoff. A state whose reference is
    # unsupported (or missing) is listed explicitly so the app, the atlas and the alert
    # sender can say "not covered" instead of applying a neighbour's policy.
    station_for_state = {state: ref['station'] for state, ref in references.items()
                         if ref.get('station') and ref.get('supported', True)
                         and not ref.get('skipped')}
    unsupported_states = {}
    for state, ref in references.items():
        if state in station_for_state:
            continue
        unsupported_states[state] = {
            'supported': False,
            'reason': ref.get('reason') or 'no in-state gauge',
            'collect_defined': ref.get('collect_defined') or [],
            'add_new': ref.get('add_new'),
            'nearest_unusable_station': ref.get('nearest_unusable_station'),
            'nearest_unusable_distance_km': ref.get('nearest_unusable_distance_km'),
        }

    overall, states, half_width, holdout = build_policy(frame, probabilities, station_for_state)

    payload = {
        'generated_from': 'data/dated/flood_dated.csv (proxy labels)',
        'fitted_on': f'validation window only ({TRAIN_END:.0%}-{VALIDATION_END:.0%} of the '
                     'timeline); the held-out test window is reported, never used for fitting',
        'cost_miss': COST_MISS,
        'cost_false_alarm': COST_FALSE_ALARM,
        'overall': overall,
        'states': states,
        'unsupported_states': unsupported_states,
        'conformal': {
            'coverage': COVERAGE,
            'half_width': round(half_width, 3),
            'empirical_coverage_on_holdout': (holdout or {}).get('conformal_empirical_coverage'),
            'method': 'split conformal on the validation window; interval = probability '
                      '+/- half_width, clipped to [0, 1]',
        },
        'holdout': holdout,
    }
    with open(OUT, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2)

    print(f'wrote {OUT}')
    print(f"validation-fitted overall: cost cutoff {overall['cost_cutoff']} "
          f"f2 cutoff {overall['f2_cutoff']} | P {overall['precision']} R {overall['recall']} "
          f"| Brier {overall['brier']} ECE {overall['ece']}")
    print(f'conformal +/- {half_width:.3f} at {COVERAGE:.0%} coverage '
          f'(empirical on holdout: {payload["conformal"]["empirical_coverage_on_holdout"]})')
    if holdout:
        row = holdout['at_cutoff']
        print(f"holdout {holdout['window'][0]} to {holdout['window'][1]}: "
              f"F2 {row['f2']} missed-flood rate {row['missed_flood_rate']} "
              f"Brier {row['brier']} ECE {row['ece']}")
    total_states = len(states) + len(unsupported_states)
    print(f"states with a supported cutoff: {len(states)} of {total_states}"
          + (f" | unsupported (no in-state gauge): {', '.join(sorted(unsupported_states))}"
             if unsupported_states else ''))


if __name__ == '__main__':
    main()
