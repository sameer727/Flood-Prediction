"""Train the sequence-aware candidate (lags) and evaluate it on real floods.

Reuses train_improved's trainer with the lag features swapped in, then scores the
result against production on the real-flood yardstick. The same promotion rule as
everywhere else: only promote if the candidate wins on BOTH ROC AUC and PR AUC.
"""
import os
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import build_sequence_features as seq
import train_improved

BASE = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
        'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']
LAG_FEATURES = BASE + seq.sequence_features()
LAG_CONSTRAINTS = [1, 1, 1, 1, 0, 1, -1, 1, 1, 1] + [1] * len(seq.sequence_features())


def main():
    output = os.path.join(ROOT, 'candidate_models', 'sequence')
    train_improved.FEATURES = LAG_FEATURES
    train_improved.MONOTONE_CONSTRAINTS = LAG_CONSTRAINTS
    sys.argv = ['train_improved',
                '--data', os.path.join(ROOT, 'data', 'dated', 'flood_dated_seq.csv'),
                '--output', output, '--calibrate', '--keep-duplicates', '--temporal-split']
    train_improved.main()

    # Evaluate on real reported floods, with lags rebuilt for the fixture rows.
    import evaluate_on_real_floods as ev
    from sklearn.metrics import roc_auc_score, average_precision_score
    import joblib

    frame = pd.read_csv(os.path.join(ROOT, 'data', 'dated', 'flood_dated_seq.csv'), parse_dates=['Date'])
    labelled = ev.rebuild_labels(frame, None)
    labelled = labelled[labelled.Date <= '2018-12-31'].sort_values('Date')
    labelled.to_csv(os.path.join(ROOT, 'data', 'dated', 'flood_real_labels_seq.csv'), index=False)
    test = labelled.iloc[int(len(labelled) * .75):]
    y = test['Target'].astype(int)

    production = joblib.load(os.path.join(ROOT, 'models', 'flood_model.pkl'))
    production_scaler = joblib.load(os.path.join(ROOT, 'models', 'scaler.save'))
    p_prod = production.predict_proba(production_scaler.transform(test[BASE]))[:, 1]

    candidate = joblib.load(os.path.join(output, 'flood_model.pkl'))
    candidate_scaler = joblib.load(os.path.join(output, 'scaler.save'))
    p_cand = candidate.predict_proba(candidate_scaler.transform(test[list(candidate.feature_names_in_)]))[:, 1]

    print('production: AUC %.3f PR %.3f' % (roc_auc_score(y, p_prod), average_precision_score(y, p_prod)))
    print('sequence:   AUC %.3f PR %.3f' % (roc_auc_score(y, p_cand), average_precision_score(y, p_cand)))
    for label, prob in (('production', p_prod), ('sequence', p_cand)):
        for cutoff in (0.12, 0.25):
            selected = prob >= cutoff
            tp = int((selected & (y == 1)).sum())
            fp = int((selected & (y == 0)).sum())
            fn = int(((~selected) & (y == 1)).sum())
            precision = tp / (tp + fp) if tp + fp else 0.0
            recall = tp / (tp + fn) if tp + fn else 0.0
            print('  %s @%.2f: P %.3f R %.3f alerts %d missed %d' % (
                label, cutoff, precision, recall, tp + fp, fn))


if __name__ == '__main__':
    main()
