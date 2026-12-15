"""Train a candidate model and score it against production on real reported floods.

This is the promotion gate. It answers one question with numbers: does the
candidate rank real reported floods better than the model in production? Nothing
is ever promoted automatically - the verdict goes to candidate_verdict.txt and the
exit code is 0 only when the candidate wins on both ROC AUC and PR AUC.
"""
import argparse
import os
import subprocess
import sys

import joblib
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

ROOT = os.path.dirname(os.path.abspath(__file__))
FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
            'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']


def score(model_dir, frame):
    model = joblib.load(os.path.join(model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(model_dir, 'scaler.save'))
    columns = list(getattr(model, 'feature_names_in_', FEATURES))
    probabilities = model.predict_proba(scaler.transform(frame[columns]))[:, 1]
    return (roc_auc_score(frame['Target'], probabilities),
            average_precision_score(frame['Target'], probabilities),
            probabilities)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default=os.path.join(ROOT, 'candidate_models'))
    parser.add_argument('--data', default=os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv'))
    parser.add_argument('--labelled', default=os.path.join(ROOT, 'data', 'dated', 'flood_real_labels.csv'))
    parser.add_argument('--skip-training', action='store_true', help='Score an existing candidate only.')
    args = parser.parse_args()

    if not args.skip_training:
        command = [sys.executable, os.path.join(ROOT, 'train_improved.py'),
                   '--data', args.data, '--output', args.output,
                   '--calibrate', '--keep-duplicates', '--temporal-split']
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
        if result.returncode != 0:
            print(result.stdout[-2000:])
            print(result.stderr[-2000:])
            raise SystemExit('candidate training failed')

    fixture = pd.read_csv(args.labelled, parse_dates=['Date']).sort_values('Date')
    test = fixture.iloc[int(len(fixture) * .75):]
    production_auc, production_pr, production_prob = score(os.path.join(ROOT, 'models'), test)
    candidate_auc, candidate_pr, candidate_prob = None, None, None
    if os.path.exists(os.path.join(args.output, 'flood_model.pkl')):
        candidate_auc, candidate_pr, candidate_prob = score(args.output, test)

    lines = [
        'candidate versus production on real reported floods',
        '',
        'window: %s to %s | rows %d | reported flood days %d' % (
            test.Date.min().date(), test.Date.max().date(), len(test), int(test.Target.sum())),
        '',
        '| model | ROC AUC | PR AUC | precision at 0.15 | recall at 0.15 |',
        '|---|---|---|---|---|',
    ]

    def row(label, auc, pr, prob):
        selected = prob >= 0.15
        y = test['Target'].astype(int)
        tp = int((selected & (y == 1)).sum())
        fp = int((selected & (y == 0)).sum())
        fn = int(((~selected) & (y == 1)).sum())
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        return '| %s | %.3f | %.3f | %.3f | %.3f |' % (label, auc, pr, precision, recall)

    lines.append(row('production', production_auc, production_pr, production_prob))
    verdict = 'no candidate model found - nothing to promote'
    if candidate_auc is not None:
        lines.append(row('candidate', candidate_auc, candidate_pr, candidate_prob))
        delta_auc = candidate_auc - production_auc
        delta_pr = candidate_pr - production_pr
        lines += ['', 'delta: ROC AUC %+.3f, PR AUC %+.3f' % (delta_auc, delta_pr)]
        if delta_auc > 0 and delta_pr > 0:
            verdict = 'CANDIDATE WINS on both metrics - review, then promote by hand'
        else:
            verdict = 'candidate does not beat production - do not promote'
    lines += ['', verdict]

    text = '\n'.join(lines)
    print(text)
    with open(os.path.join(ROOT, 'candidate_verdict.txt'), 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text + '\n')
    return 0 if verdict.startswith('CANDIDATE WINS') else 1


if __name__ == '__main__':
    sys.exit(main())
