"""Read-only diagnostics for the saved flood model.

Answers three questions without touching models/:
  1. Are the probabilities calibrated (does 20% mean 20%)?
  2. Does raising a hazard (river level, rainfall) reliably raise the risk?
  3. What decision threshold matches an early-warning goal?

Usage: python diagnose_probability.py [--data data/flood_dataset.csv] [--holdout 0.25]
"""
import argparse
import os

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score, precision_recall_curve
from sklearn.model_selection import train_test_split

ROOT = os.path.dirname(os.path.abspath(__file__))
FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
            'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']
# Which direction each feature should push flood risk. +1 = more is riskier.
EXPECTED_DIRECTION = {
    'Annual Rainfall': 1, 'Seasonal Rainfall': 1, 'Cloud Cover': 1, 'Humidity': 1,
    'Temperature': 0, 'River Water Level': 1, 'Drainage Capacity': -1, 'Water Flow': 1,
    'Reservoir Level': 1, 'Soil Moisture': 1,
}


def load_model(model_dir=None):
    model_dir = model_dir or f'{ROOT}/models'
    model = joblib.load(f'{model_dir}/flood_model.pkl')
    transform = joblib.load(f'{model_dir}/scaler.save')
    return model, transform


def predict(model, transform, frame):
    scaled = pd.DataFrame(transform.transform(frame), columns=FEATURES, index=frame.index)
    return model.predict_proba(scaled)[:, 1]


def calibration_table(probabilities, labels, bins=10):
    frame = pd.DataFrame({'p': probabilities, 'y': labels})
    frame['bucket'] = pd.cut(frame.p, np.linspace(0, 1, bins + 1), include_lowest=True)
    grouped = frame.groupby('bucket', observed=True).agg(
        samples=('y', 'size'), predicted=('p', 'mean'), observed=('y', 'mean'))
    return grouped


def response_sweep(model, transform, frame, feature, steps=11):
    base = frame.median(numeric_only=True)[FEATURES].to_frame().T
    low, high = frame[feature].quantile(0.01), frame[feature].quantile(0.99)
    rows = []
    for value in np.linspace(low, high, steps):
        sample = base.copy()
        sample[feature] = value
        rows.append((round(float(value), 2), round(float(predict(model, transform, sample)[0]) * 100, 2)))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', default=f'{ROOT}/data/flood_dataset.csv')
    parser.add_argument('--holdout', type=float, default=0.25)
    parser.add_argument('--model-dir', default=None, help='Folder holding flood_model.pkl and scaler.save.')
    args = parser.parse_args()

    frame = pd.read_csv(args.data)
    frame = frame.dropna(subset=FEATURES + ['Target'])
    model, transform = load_model(args.model_dir)

    print(f'rows used: {len(frame)} | flood rate: {frame.Target.mean():.3f}')

    _, holdout, _, holdout_labels = train_test_split(
        frame[FEATURES], frame.Target, test_size=args.holdout, stratify=frame.Target, random_state=42)
    holdout_probabilities = predict(model, transform, holdout)
    print(f'holdout ROC AUC: {roc_auc_score(holdout_labels, holdout_probabilities):.3f}')

    print('\ncalibration (predicted vs observed flood rate)')
    print(calibration_table(holdout_probabilities, holdout_labels).round(3).to_string())

    print('\nfeature response (other features held at the median)')
    for feature in FEATURES:
        sweep = response_sweep(model, transform, frame, feature)
        direction = EXPECTED_DIRECTION.get(feature, 0)
        values = [p for _, p in sweep]
        monotone = all(b >= a for a, b in zip(values, values[1:]))
        inverted = all(b <= a for a, b in zip(values, values[1:]))
        if direction == 1:
            okay = monotone
        elif direction == -1:
            okay = inverted
        else:
            okay = True
        flag = 'ok' if okay else 'NOT MONOTONE'
        print(f'  {feature:<20} {sweep[0][1]:5.1f}% -> {sweep[-1][1]:5.1f}%  [{flag}]')

    precision, recall, thresholds = precision_recall_curve(holdout_labels, holdout_probabilities)
    print('\nthreshold trade-off on the holdout')
    print('  cutoff  precision  recall   missed floods')
    for cutoff in (0.30, 0.40, 0.50, 0.60, 0.70, 0.80):
        selected = holdout_probabilities >= cutoff
        tp = int(((selected == 1) & (holdout_labels == 1)).sum())
        fp = int(((selected == 1) & (holdout_labels == 0)).sum())
        fn = int(((selected == 0) & (holdout_labels == 1)).sum())
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        print(f'  {cutoff:.2f}    {prec:8.3f}  {rec:6.3f}   {fn}')

    beta_squared = 4.0  # F2: recall matters twice as much as precision
    f2 = (1 + beta_squared) * precision * recall / (beta_squared * precision + recall + 1e-12)
    best = int(np.nanargmax(f2[:-1]))
    print(f'\nF2-optimal cutoff: {thresholds[best]:.3f} '
          f'(precision {precision[best]:.3f}, recall {recall[best]:.3f})')


if __name__ == '__main__':
    main()
