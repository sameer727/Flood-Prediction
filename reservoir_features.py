"""Causal upstream-reservoir features per gauge-day.

Uses only telemetry dated on or before each day, joined through the HydroBASINS linkage
(``reservoir_gauge_links.json``), so the features are safe for a temporal split.

Features per (gauge, date)
--------------------------
up_res_pct_full_weighted    capacity-weighted % full across linked upstream dams
up_res_pct_full_max         the fullest linked dam - one full dam is a spill trigger
up_res_pct_full_delta_3d    3-day change of the weighted value (fill rate)
up_res_outflow_total        summed upstream release (cusecs)
up_res_outflow_ratio_7d     today's release vs the trailing 7-day mean (floored denominator)
up_res_spill_risk           1.0 when the fullest dam is at or above SPILL_THRESHOLD
up_res_telemetry_available  1 when any linked dam reported that day, else 0

Availability is explicit so a downstream model can tell "no upstream dam" and "dam exists
but no telemetry today" apart from a real zero. Missing telemetry stays NaN.
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

import reservoir_telemetry as telemetry

ROOT = os.path.dirname(os.path.abspath(__file__))
LINKS = os.path.join(ROOT, 'data', 'hydrobasins', 'reservoir_gauge_links.json')
CANONICAL = telemetry.OUT
OUT = os.path.join(ROOT, 'data', 'dated', 'reservoir_features.csv')

SPILL_THRESHOLD = 85.0
FLOW_FLOOR_CUSECS = 100.0

FEATURES: List[str] = [
    'up_res_pct_full_weighted', 'up_res_pct_full_max', 'up_res_pct_full_delta_3d',
    'up_res_outflow_total', 'up_res_outflow_ratio_7d', 'up_res_spill_risk',
    'up_res_telemetry_available',
]


def load_links(path: str = LINKS) -> Dict[str, Dict[str, Any]]:
    if not os.path.exists(path):
        raise SystemExit(f'{path} not found - run: python reservoir_basin_link.py')
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    return payload.get('gauges') or {}


def load_telemetry(path: str = CANONICAL) -> pd.DataFrame:
    """Canonical telemetry as a tidy frame; numeric columns stay float with NaN."""
    rows = telemetry.read_canonical(path)
    if not rows:
        return pd.DataFrame(columns=['date', 'reservoir_id', 'pct_full',
                                     'outflow_cusecs', 'storage_bcm', 'source'])
    frame = pd.DataFrame(rows)
    frame['date'] = pd.to_datetime(frame['date'], errors='coerce')
    for column in ('pct_full', 'outflow_cusecs', 'storage_bcm', 'live_capacity_bcm'):
        frame[column] = pd.to_numeric(frame.get(column), errors='coerce')
    # One reading per reservoir-day: prefer the newest row (manual over fixture sources).
    preference = {'manual_csv': 0, 'wris': 1, 'cwc': 2}
    frame['preference'] = frame['source'].map(preference).fillna(9)
    frame = (frame.sort_values(['reservoir_id', 'date', 'preference'])
             .drop_duplicates(subset=['reservoir_id', 'date'], keep='first'))
    return frame.drop(columns=['preference']).reset_index(drop=True)


def gauge_features(linked: Sequence[Dict[str, Any]], telemetry_frame: pd.DataFrame,
                   dates: pd.DatetimeIndex, spill_threshold: float = SPILL_THRESHOLD) -> pd.DataFrame:
    """Features for one gauge over ``dates``. ``linked`` carries capacity per reservoir."""
    capacities = {item['reservoir_id']: float(item.get('live_capacity_bcm') or 0.0)
                  for item in linked}
    ids = [item['reservoir_id'] for item in linked]
    subset = telemetry_frame[telemetry_frame['reservoir_id'].isin(ids)] if len(telemetry_frame) else \
        telemetry_frame.iloc[0:0]

    if subset.empty:
        empty = pd.DataFrame({'date': dates})
        for column in FEATURES:
            empty[column] = np.nan
        empty['up_res_telemetry_available'] = 0
        return empty

    pivot_pct = subset.pivot_table(index='date', columns='reservoir_id', values='pct_full',
                                   aggfunc='last').reindex(dates)
    pivot_out = subset.pivot_table(index='date', columns='reservoir_id', values='outflow_cusecs',
                                   aggfunc='last').reindex(dates)

    weights = pd.Series({rid: capacities.get(rid, 0.0) for rid in ids}, dtype='float64')
    if weights.sum() <= 0:
        weights = pd.Series(1.0, index=ids, dtype='float64')
    weights = weights / weights.sum()

    pct_columns = [column for column in pivot_pct.columns if column in weights.index]
    weighted = (pivot_pct[pct_columns].mul(weights[pct_columns], axis=1)
                .sum(axis=1, min_count=1))
    heaviest = pivot_pct[pct_columns].max(axis=1)

    out_columns = [column for column in pivot_out.columns if column in weights.index]
    outflow_total = pivot_out[out_columns].sum(axis=1, min_count=1)
    trailing = outflow_total.rolling(7, min_periods=1).mean()
    # floored denominator: a dry-season release of a few cusecs must not explode the ratio
    outflow_ratio = outflow_total / trailing.clip(lower=FLOW_FLOOR_CUSECS)

    features = pd.DataFrame({'date': dates})
    features['up_res_pct_full_weighted'] = weighted.to_numpy()
    features['up_res_pct_full_max'] = heaviest.to_numpy()
    features['up_res_pct_full_delta_3d'] = (weighted - weighted.shift(3)).to_numpy()
    features['up_res_outflow_total'] = outflow_total.to_numpy()
    features['up_res_outflow_ratio_7d'] = outflow_ratio.to_numpy()
    features['up_res_spill_risk'] = np.where(heaviest.notna(),
                                             (heaviest >= spill_threshold).astype(float), np.nan)
    features['up_res_telemetry_available'] = (
        (pivot_pct[pct_columns].notna().any(axis=1) |
         pivot_out[out_columns].notna().any(axis=1)).astype(int).to_numpy())
    return features


def build(links_path: str = LINKS, telemetry_path: str = CANONICAL,
          dated_path: str = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv'),
          out_path: str = OUT) -> pd.DataFrame:
    """Features for every gauge in the dated dataset (NaN when no telemetry exists)."""
    gauges = load_links(links_path)
    telemetry_frame = load_telemetry(telemetry_path)
    if os.path.exists(dated_path):
        dated = pd.read_csv(dated_path, parse_dates=['Date'], usecols=['Date', 'Station'])
        date_index = pd.DatetimeIndex(sorted(dated['Date'].unique()))
        stations = sorted(dated['Station'].unique())
    else:
        date_index = pd.DatetimeIndex(sorted(telemetry_frame['date'].dropna().unique())) \
            if len(telemetry_frame) else pd.DatetimeIndex([])
        stations = sorted(gauges)

    frames: List[pd.DataFrame] = []
    for station in stations:
        linked = (gauges.get(station) or {}).get('upstream_reservoirs') or []
        features = gauge_features(linked, telemetry_frame, date_index)
        features['Station'] = station
        frames.append(features)
    combined = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if len(combined):
        combined['Date'] = combined['date']
        combined = combined[['Date', 'Station'] + FEATURES].sort_values(
            ['Station', 'Date']).reset_index(drop=True)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        combined.to_csv(out_path, index=False)
    return combined


def coverage(frame: pd.DataFrame) -> Dict[str, Any]:
    if not len(frame):
        return {'rows': 0, 'stations': 0, 'stations_with_telemetry': 0,
                'feature_null_rate': {column: None for column in FEATURES}}
    with_telemetry = int(((frame['up_res_telemetry_available'] == 1)
                          & frame['up_res_pct_full_weighted'].notna()).sum())
    return {
        'rows': int(len(frame)),
        'stations': int(frame['Station'].nunique()),
        'rows_with_telemetry': with_telemetry,
        'stations_with_telemetry': int(frame.loc[frame['up_res_telemetry_available'] == 1,
                                                'Station'].nunique()),
        'feature_null_rate': {column: round(float(frame[column].isna().mean()), 4)
                              for column in FEATURES},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--links', default=LINKS)
    parser.add_argument('--telemetry', default=CANONICAL)
    parser.add_argument('--dated', default=os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv'))
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args(argv)

    frame = build(args.links, args.telemetry, args.dated, args.out)
    summary = coverage(frame)
    print(f'wrote {args.out}' if len(frame) else 'no features written (no gauges)')
    print(f"  rows {summary['rows']:,} | gauges {summary['stations']} | "
          f"rows with telemetry {summary.get('rows_with_telemetry', 0):,} | "
          f"gauges with telemetry {summary.get('stations_with_telemetry', 0)}")
    if summary['rows']:
        print('  null rate: ' + ', '.join(
            f'{column}={rate}' for column, rate in summary['feature_null_rate'].items()))
    if not summary.get('rows_with_telemetry'):
        print('  NOTE: no reservoir telemetry exists yet, so every feature is NaN by design '
              '(up_res_telemetry_available=0) - nothing was imputed with zeros.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
