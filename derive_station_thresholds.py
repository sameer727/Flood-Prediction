"""Derive per-station discharge thresholds from the collected station-day dataset.

The river-outlook endpoint compares GloFAS forecast discharge against each gauge's
own historical percentiles, so a "watch" means the same thing on the Cauvery as on
the Brahmaputra. Writes data/dated/station_thresholds.json (committed, small).
"""
import json
import os

import pandas as pd

import build_dated_dataset as collector

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
OUT = os.path.join(ROOT, 'data', 'dated', 'station_thresholds.json')


def main():
    if not os.path.exists(DATA):
        raise SystemExit('data/dated/flood_dated.csv not found; run build_dated_dataset.py first.')
    frame = pd.read_csv(DATA, parse_dates=['Date'])
    coords = {name: (lat, lon) for name, lat, lon, basin in collector.STATIONS}
    thresholds = {}
    for station, group in frame.groupby('Station'):
        if station not in coords:
            continue
        lat, lon = coords[station]
        quantiles = group['Water Flow'].quantile([0.50, 0.80, 0.90, 0.95])
        thresholds[station] = {
            'lat': lat, 'lon': lon,
            'basin': group['Basin'].iloc[0] if 'Basin' in group else '',
            'days': int(len(group)),
            'first_day': group['Date'].min().date().isoformat(),
            'last_day': group['Date'].max().date().isoformat(),
            'discharge_p50': round(float(quantiles.loc[0.50]), 1),
            'discharge_p80': round(float(quantiles.loc[0.80]), 1),
            'discharge_p90': round(float(quantiles.loc[0.90]), 1),
            'discharge_p95': round(float(quantiles.loc[0.95]), 1),
            'flood_proxy_rate': round(float(group['Target'].mean()), 4),
        }
    payload = {
        'generated_from': 'data/dated/flood_dated.csv',
        'stations': len(thresholds),
        'bands': {'watch': 'discharge >= p80 of that gauge history',
                  'warn': 'discharge >= p95 of that gauge history'},
        'gauges': thresholds,
    }
    with open(OUT, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2)
    print(f'wrote {OUT}: {len(thresholds)} gauges')


if __name__ == '__main__':
    main()
