"""Causal upstream-catchment features per station-day.

Everything here uses data from day ``t`` and earlier only: rolling sums, an exponentially
decayed antecedent precipitation index, and a ratio against local rain. Nothing reads a
future row, so the features are safe for a temporal split.

Feature set (per station-day)
-----------------------------
near band (0-150 km upstream, 1-3 day peaks)
    up_near_rain_1d, up_near_rain_3d, up_near_rain_7d
far band (150-400 km upstream, 3-7 day flood waves)
    up_far_rain_3d, up_far_rain_7d, up_far_rain_14d
shape of the event
    up_basin_api_7d          exponential antecedent index over both bands (decay 0.85)
    up_to_local_rain_ratio   upstream 3-day rain / local 3-day rain

Headwater and coastal gauges have no far band, so the three ``far`` features stay ``NaN``.
That is deliberate: XGBoost handles NaN, the scaler pipeline imputes a median for models
that need a number, and a zero would claim "no upstream rain" which is false.

Usage:
    python upstream_features.py                     # writes data/dated/upstream_features.csv
    python upstream_features.py --summary           # coverage report only
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
PARTS = os.path.join(ROOT, 'data', 'dated', 'upstream_rain_parts')
DATED = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
OUT = os.path.join(ROOT, 'data', 'dated', 'upstream_features.csv')
BASINS = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')

FEATURES: List[str] = [
    'up_near_rain_1d', 'up_near_rain_3d', 'up_near_rain_7d',
    'up_far_rain_3d', 'up_far_rain_7d', 'up_far_rain_14d',
    'up_basin_api_7d', 'up_to_local_rain_ratio',
]
API_DECAY = 0.85
API_WINDOW_DAYS = 21
#: Local rain below this is treated as "no local rain" and the ratio becomes NaN
#: instead of exploding when dividing by ~0.
LOCAL_RAIN_FLOOR_MM = 1.0


def load_parts(parts_dir: str = PARTS) -> Dict[str, pd.DataFrame]:
    """station -> daily upstream rain frame, validated on read."""
    frames: Dict[str, pd.DataFrame] = {}
    for path in sorted(glob.glob(os.path.join(parts_dir, '*.csv'))):
        frame = pd.read_csv(path, parse_dates=['date'])
        missing = {'date', 'up_near_rain_mm', 'up_far_rain_mm'} - set(frame.columns)
        if missing:
            raise ValueError(f'{os.path.basename(path)}: missing columns {sorted(missing)}')
        if frame['date'].duplicated().any():
            raise ValueError(f'{os.path.basename(path)}: duplicated dates')
        name = os.path.splitext(os.path.basename(path))[0].replace('_', ' ')
        frames[name] = frame.sort_values('date').reset_index(drop=True)
    return frames


def station_features(frame: pd.DataFrame, local: Optional[pd.DataFrame] = None,
                     decay: float = API_DECAY) -> pd.DataFrame:
    """Causal features for one station. ``local`` must carry Date + local 3-day rain."""
    ordered = frame.sort_values('date').reset_index(drop=True).copy()
    near = ordered['up_near_rain_mm'].astype('float64')
    far = ordered['up_far_rain_mm'].astype('float64') if 'up_far_rain_mm' in ordered else \
        pd.Series(np.nan, index=ordered.index)

    features = pd.DataFrame({'date': ordered['date']})
    features['up_near_rain_1d'] = near
    features['up_near_rain_3d'] = near.rolling(3, min_periods=1).sum()
    features['up_near_rain_7d'] = near.rolling(7, min_periods=1).sum()
    features['up_far_rain_3d'] = far.rolling(3, min_periods=1).sum()
    features['up_far_rain_7d'] = far.rolling(7, min_periods=1).sum()
    features['up_far_rain_14d'] = far.rolling(14, min_periods=1).sum()

    # Antecedent precipitation index: only past and present days, exponential weights.
    combined = pd.concat([near, far], axis=1).mean(axis=1, skipna=True)
    api = pd.Series(0.0, index=combined.index, dtype='float64')
    weight = 1.0
    for offset in range(API_WINDOW_DAYS):
        shifted = combined.shift(offset)
        api = api.add(shifted.fillna(0.0) * weight)
        weight *= decay
    api = api.where(combined.notna().rolling(API_WINDOW_DAYS, min_periods=1).max().astype(bool))
    features['up_basin_api_7d'] = api

    if local is not None and len(local):
        local_frame = local.rename(columns={'Date': 'date'})[['date', 'local_rain_3d']]
        merged = features.merge(local_frame, on='date', how='left')
        upstream_3d = merged['up_near_rain_3d']
        local_3d = merged['local_rain_3d']
        # A floor, not a NaN: "dry at the gauge, storm upstream" is exactly the signal
        # this feature exists to catch, so clamp the denominator instead of dropping it.
        denominator = local_3d.clip(lower=LOCAL_RAIN_FLOOR_MM)
        ratio = (upstream_3d / denominator).where(local_3d.notna())
        features['up_to_local_rain_ratio'] = ratio.to_numpy()
    else:
        features['up_to_local_rain_ratio'] = np.nan
    return features


def local_rain(reference: pd.DataFrame, station: str) -> pd.DataFrame:
    """Local 3-day rain for a station from the dated dataset (already causal)."""
    rows = reference[reference['Station'] == station][['Date', 'Rain 3 Days']]
    return rows.rename(columns={'Rain 3 Days': 'local_rain_3d'})


def build(parts_dir: str = PARTS, dated_path: str = DATED,
          out_path: str = OUT) -> pd.DataFrame:
    """Assemble every station's features, then attach the station column."""
    parts = load_parts(parts_dir)
    if not parts:
        raise SystemExit(f'no upstream rain parts in {parts_dir} - run catchment_rainfall.py')
    reference = pd.read_csv(dated_path, parse_dates=['Date'],
                            usecols=['Date', 'Station', 'Rain 3 Days'])
    frames = []
    for name, frame in parts.items():
        features = station_features(frame, local_rain(reference, name))
        features['Station'] = name
        frames.append(features)
    combined = pd.concat(frames, ignore_index=True)
    combined['Date'] = combined['date']
    combined = combined.drop(columns=['date'])
    ordered = ['Date', 'Station'] + FEATURES
    combined = combined[ordered].sort_values(['Station', 'Date']).reset_index(drop=True)
    combined.to_csv(out_path, index=False)
    return combined


def coverage(frame: pd.DataFrame) -> Dict[str, Any]:
    """Per-station and per-feature coverage, so gaps are visible rather than implied."""
    rows = []
    for station, group in frame.groupby('Station'):
        rows.append({
            'station': station,
            'days': int(len(group)),
            'near_present': int(group['up_near_rain_1d'].notna().sum()),
            'far_present': int(group['up_far_rain_3d'].notna().sum()),
            'has_far_band': bool(group['up_far_rain_3d'].notna().any()),
            'ratio_present': int(group['up_to_local_rain_ratio'].notna().sum()),
        })
    return {'stations': rows,
            'total_rows': int(len(frame)),
            'feature_null_rate': {column: round(float(frame[column].isna().mean()), 4)
                                  for column in FEATURES}}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--parts', default=PARTS)
    parser.add_argument('--dated', default=DATED)
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--summary', action='store_true', help='Do not write, just report.')
    args = parser.parse_args(argv)

    frame = build(args.parts, args.dated, args.out)
    summary = coverage(frame)
    print(f'wrote {args.out}: {summary["total_rows"]:,} station-days, '
          f'{len(summary["stations"])} stations')
    print('null rate per feature: ' + ', '.join(
        f'{column}={rate:.3f}' for column, rate in summary['feature_null_rate'].items()))
    with_far = [row['station'] for row in summary['stations'] if row['has_far_band']]
    without_far = [row['station'] for row in summary['stations'] if not row['has_far_band']]
    print(f"far band present: {len(with_far)} | headwater/coastal (NaN by design): "
          f"{len(without_far)} {without_far[:8]}")
    if args.summary:
        print(json.dumps(summary['feature_null_rate'], indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
