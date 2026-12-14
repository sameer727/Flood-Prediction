"""Score any model folder against real observed floods (Dartmouth/GFD catalog).

The discharge-percentile label is only a proxy, so model selection must be judged
on events people actually reported. This script joins the GFD event windows
(began-ended, centroid within 150 km of a gauge) to the collected station-day data
and reports, on a strictly out-of-time window (2018):

    ROC AUC, PR AUC, and the precision/recall trade-off per cutoff.

Usage:
    python evaluate_on_real_floods.py                 # scores models/
    python evaluate_on_real_floods.py --model-dir candidate_models
"""
import argparse
import math
import os

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score, average_precision_score

ROOT = os.path.dirname(os.path.abspath(__file__))
LABELLED = os.path.join(ROOT, 'data', 'dated', 'flood_real_labels.csv')
GFD = os.path.join(ROOT, 'data', 'global', 'gfd_events.csv')
FEATURES = ['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
            'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture']


def rebuild_labels(frame, stations, radius_km=150.0):
    """Attach real-event labels: 1 inside a reported event, 0 clear days, -1 ambiguous."""
    import build_dated_dataset as collector
    gfd = pd.read_csv(GFD)
    began = pd.to_datetime(gfd['dfo_began'], format='%m/%d/%y', errors='coerce')
    ended = pd.to_datetime(gfd['dfo_ended'], format='%m/%d/%y', errors='coerce')
    gfd = gfd.assign(began=began, ended=ended).dropna(subset=['began', 'ended'])
    belt = 'India|Bangladesh|Nepal|Pakistan|Myanmar|Thailand|Sri Lanka'
    events = gfd[gfd['dfo_country'].str.contains(belt, case=False, na=False)]
    events = events[(events.began >= '2015-01-01') & (events.began <= '2019-06-30')]

    coords = {name: (lat, lon) for name, lat, lon, _ in collector.STATIONS}
    labelled = []
    for name, group in frame.groupby('Station'):
        if name not in coords:
            continue
        lat, lon = coords[name]
        gaps = events.apply(lambda r: distance_km(lat, lon, r.dfo_centroid_y, r.dfo_centroid_x),
                            axis=1)
        near = events[gaps <= radius_km]
        q80 = group['Water Flow'].quantile(0.80)
        labels = pd.Series(-1, index=group.index)
        begins = near.began.values.astype('datetime64[D]')
        ended = near.ended.values.astype('datetime64[D]')
        for index, day in group['Date'].items():
            day_d = np.datetime64(pd.Timestamp(day), 'D')
            inside = bool(((day_d >= begins) & (day_d <= ended)).any())
            gap_days = int(np.min(np.abs((begins - day_d).astype(int)))) if len(begins) else 9999
            if inside:
                labels.loc[index] = 1
            elif (group.loc[index, 'Water Flow'] < q80) and gap_days > 30:
                labels.loc[index] = 0
        labelled.append(group.assign(Target=labels))
    out = pd.concat(labelled)
    return out[out.Target >= 0].copy()


def distance_km(lat_a, lon_a, lat_b, lon_b):
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    dphi = math.radians(lat_b - lat_a)
    dlam = math.radians(lon_b - lon_a)
    half_phi = math.sin(dphi / 2.0)
    half_lambda = math.sin(dlam / 2.0)
    h = half_phi * half_phi + math.cos(phi_a) * math.cos(phi_b) * half_lambda * half_lambda
    return 2.0 * 6371.0 * math.asin(math.sqrt(h))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', default=os.path.join(ROOT, 'models'))
    parser.add_argument('--labelled', default=LABELLED)
    args = parser.parse_args()

    frame = pd.read_csv(args.labelled, parse_dates=['Date']).sort_values('Date')
    test = frame.iloc[int(len(frame) * .75):]
    X, y = test[FEATURES], test['Target'].astype(int)
    model = joblib.load(os.path.join(args.model_dir, 'flood_model.pkl'))
    scaler = joblib.load(os.path.join(args.model_dir, 'scaler.save'))
    prob = model.predict_proba(scaler.transform(X))[:, 1]

    print('real-flood evaluation (Dartmouth/GFD reported events)')
    print('window: %s to %s | rows %d | reported flood days %d' % (
        test.Date.min().date(), test.Date.max().date(), len(test), int(y.sum())))
    print('ROC AUC %.3f | PR AUC %.3f' % (roc_auc_score(y, prob),
                                          average_precision_score(y, prob)))
    print('cutoff  precision  recall  alerts  missed')
    for cutoff in (0.05, 0.08, 0.10, 0.12, 0.15, 0.20, 0.25, 0.30, 0.50):
        selected = prob >= cutoff
        tp = int((selected & (y == 1)).sum())
        fp = int((selected & (y == 0)).sum())
        fn = int(((~selected) & (y == 1)).sum())
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        print('  %.2f     %.3f     %.3f   %5d   %4d' % (cutoff, precision, recall, tp + fp, fn))
    print('\nNotes: reports cover 2015-2018 only, so 2018 is the evaluation year. '
          'A flood REPORT is a harder target than a discharge percentile; treat these '
          'numbers as the honest yardstick for model changes.')


if __name__ == '__main__':
    main()
