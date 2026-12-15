"""Upstream catchment rainfall, sampled on the HydroBASINS watershed.

Two modes live here:

``--mode basins`` (default)
    Uses ``data/hydrobasins/station_upstream_basins.json``: for every gauge, the
    area-weighted ``near`` (0-150 km) and ``far`` (150-400 km) upstream sample points.
    Identical points are collapsed onto a ~0.15 degree grid so ERA5/Open-Meteo is queried
    once per grid cell no matter how many gauges share it.

``--mode radial``
    The original 5-point cross around the gauge, kept for reference and for the tests that
    pin its behaviour. It samples across watershed boundaries and is no longer used to
    build features.

Resilience rules (guardrail: never silently impute)
---------------------------------------------------
* per-cell cache files make the run resumable and idempotent;
* HTTP 429/5xx retries with exponential backoff plus jitter;
* every table is schema-validated on write and read (date continuity, ``precip_mm >= 0``);
* a missing day stays ``NaN`` and is counted. A station whose missing rate exceeds
  ``--max-missing-rate`` is reported as failed instead of being papered over with zeros.

Usage:
    python catchment_rainfall.py --mode basins --start 2015-01-01 --end 2024-12-31
    python catchment_rainfall.py --mode radial --stations 6
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

import build_dated_dataset as collector

ROOT = os.path.dirname(os.path.abspath(__file__))
PARTS = os.path.join(ROOT, 'data', 'dated', 'catchment_parts')
OUTPUT = os.path.join(ROOT, 'data', 'dated', 'catchment_rain.csv')
UPSTREAM_JSON = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')
CELL_DIR = os.path.join(ROOT, 'data', 'dated', 'upstream_rain_cells')
UPSTREAM_PARTS = os.path.join(ROOT, 'data', 'dated', 'upstream_rain_parts')
UPSTREAM_SUMMARY = os.path.join(ROOT, 'data', 'dated', 'upstream_rain_summary.json')
ARCHIVE = 'https://archive-api.open-meteo.com/v1/archive'
GRID_DEGREES = 0.15
BATCH_SIZE = 8
MAX_MISSING_RATE = 0.05


# ------------------------------------------------------------------------ legacy radial


def sample_points(lat, lon, radius_km):
    """Centre plus four compass points, roughly radius_km away."""
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * max(0.2, abs(math.cos(math.radians(lat)))))
    return [(lat, lon), (lat + dlat, lon), (lat, lon + dlon), (lat - dlat, lon), (lat, lon - dlon)]


def fetch_points(points, start, end, retries=3):
    latitudes = ','.join('%.4f' % lat for lat, _lon in points)
    longitudes = ','.join('%.4f' % lon for _lat, lon in points)
    url = (f'{ARCHIVE}?latitude={latitudes}&longitude={longitudes}'
           f'&start_date={start}&end_date={end}&daily=precipitation_sum&timezone=UTC')
    delay = 5.0
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'RisingWaters/2.0'})
            with urllib.request.urlopen(request, timeout=120) as response:
                payload = json.loads(response.read().decode('utf-8'))
            return payload if isinstance(payload, list) else [payload]
        except (urllib.error.URLError, TimeoutError) as err:
            if attempt == retries:
                raise
            sleep_for = delay + random.uniform(0, delay / 2)
            print(f'  retry {attempt} after {err}; sleeping {sleep_for:.1f}s')
            time.sleep(sleep_for)
            delay *= 2
    raise RuntimeError('unreachable')


def build_station(name, lat, lon, start, end, radius_km, pause):
    destination = os.path.join(PARTS, name.replace('/', '_').replace(' ', '_') + '.csv')
    if os.path.exists(destination):
        return destination, 0
    points = sample_points(lat, lon, radius_km)
    responses = fetch_points(points, start, end)
    dates = responses[0]['daily']['time']
    columns = []
    for response in responses:
        values = response['daily']['precipitation_sum']
        columns.append([float('nan') if value is None else float(value) for value in values])
    os.makedirs(PARTS, exist_ok=True)
    with open(destination, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['Date', 'Station', 'rain_point', 'rain_areal'])
        for index, day in enumerate(dates):
            row = [columns[column][index] for column in range(len(columns))]
            writer.writerow([day, name, round(row[0], 2),
                             round(sum(row) / len(row), 2)])
    time.sleep(pause)
    return destination, 1


def merge(parts_dir=PARTS, output=OUTPUT):
    if not os.path.isdir(parts_dir):
        raise SystemExit(f'no catchment parts at {parts_dir}')
    files = sorted(os.path.join(parts_dir, name) for name in os.listdir(parts_dir)
                   if name.endswith('.csv'))
    if not files:
        raise SystemExit('no catchment parts collected')
    with open(output, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['Date', 'Station', 'rain_point', 'rain_areal'])
        rows = 0
        for path in files:
            with open(path, 'r', encoding='utf-8', newline='') as part:
                reader = csv.reader(part)
                next(reader, None)
                for row in reader:
                    writer.writerow(row)
                    rows += 1
    print(f'merged {len(files)} gauges into {rows:,} catchment rows -> {output}')


# -------------------------------------------------------------------- grid cell fetching


def cell_key(lat: float, lon: float, grid: float = GRID_DEGREES) -> str:
    """Stable identifier for a snapped grid cell."""
    snapped_lat = round(round(lat / grid) * grid, 4)
    snapped_lon = round(round(lon / grid) * grid, 4)
    return f'{snapped_lat:.4f}_{snapped_lon:.4f}'


def cell_path(key: str) -> str:
    return os.path.join(CELL_DIR, f'{key}.csv')


def load_cell(key: str, start: str, end: str) -> Optional[pd.DataFrame]:
    """Read a cached cell if it covers the requested window and passes validation."""
    path = cell_path(key)
    if not os.path.exists(path):
        return None
    frame = pd.read_csv(path, parse_dates=['date'])
    if frame.empty:
        return None
    if frame['date'].min() > pd.Timestamp(start) or frame['date'].max() < pd.Timestamp(end):
        return None
    validate_cell(frame, key)
    return frame


def validate_cell(frame: pd.DataFrame, key: str) -> None:
    """Schema validation; raises so a corrupt cache is never silently used."""
    for column in ('date', 'precip_mm'):
        if column not in frame.columns:
            raise ValueError(f'cell {key}: missing column {column}')
    if frame['date'].duplicated().any():
        raise ValueError(f'cell {key}: duplicated dates')
    values = pd.to_numeric(frame['precip_mm'], errors='coerce')
    if (values.dropna() < 0).any():
        raise ValueError(f'cell {key}: negative precipitation')
    ordered = frame.sort_values('date')['date']
    gaps = ordered.diff().dt.days.dropna()
    if len(gaps) and (gaps > 1).any():
        raise ValueError(f'cell {key}: non-continuous dates')


def fetch_cells(keys: Sequence[str], coords: Dict[str, Tuple[float, float]], start: str,
                end: str, pause: float = 1.0, retries: int = 4) -> Dict[str, pd.DataFrame]:
    """Fetch several grid cells, batching multiple coordinates into one request."""
    os.makedirs(CELL_DIR, exist_ok=True)
    frames: Dict[str, pd.DataFrame] = {}
    pending = []
    for key in keys:
        cached = load_cell(key, start, end)
        if cached is not None:
            frames[key] = cached
        else:
            pending.append(key)

    for offset in range(0, len(pending), BATCH_SIZE):
        batch = pending[offset:offset + BATCH_SIZE]
        latitudes = ','.join('%.4f' % coords[key][0] for key in batch)
        longitudes = ','.join('%.4f' % coords[key][1] for key in batch)
        url = (f'{ARCHIVE}?latitude={latitudes}&longitude={longitudes}'
               f'&start_date={start}&end_date={end}&daily=precipitation_sum&timezone=UTC')
        delay = 5.0
        payload = None
        for attempt in range(1, retries + 1):
            try:
                request = urllib.request.Request(url, headers={'User-Agent': 'RisingWaters/2.0'})
                with urllib.request.urlopen(request, timeout=180) as response:
                    payload = json.loads(response.read().decode('utf-8'))
                break
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt == retries:
                    print(f'  batch failed permanently: {error}')
                    payload = None
                    break
                sleep_for = delay + random.uniform(0, delay / 2)
                print(f'  retry {attempt} ({error}); sleeping {sleep_for:.1f}s')
                time.sleep(sleep_for)
                delay *= 2
        if payload is None:
            continue
        responses = payload if isinstance(payload, list) else [payload]
        for key, response in zip(batch, responses):
            daily = response.get('daily') or {}
            dates = daily.get('time') or []
            values = daily.get('precipitation_sum') or []
            if not dates:
                continue
            frame = pd.DataFrame({
                'date': pd.to_datetime(dates),
                'precip_mm': [float('nan') if value is None else float(value) for value in values],
            })
            frame.to_csv(cell_path(key), index=False)
            validate_cell(frame, key)
            frames[key] = frame
        print(f'  fetched {len(batch)} cells ({offset + len(batch)}/{len(pending)})')
        time.sleep(pause)
    return frames


# ------------------------------------------------------------- basin-weighted aggregation


def weighted_series(points: Sequence[Dict[str, Any]], frames: Dict[str, pd.DataFrame],
                    start: str, end: str) -> Tuple[pd.Series, pd.Series]:
    """Area-weighted rain for one band plus its per-day missingness indicator.

    Missing days stay NaN. If any weighted point of a band lacks a day, the weighted value
    for that day is NaN and the flag is 1 - partial coverage is never reported as a real
    number, and never as zero.
    """
    index = pd.date_range(start, end, freq='D')
    if not points:
        return pd.Series(float('nan'), index=index, dtype='float64'), \
               pd.Series(1, index=index, dtype='int64')
    total = pd.Series(0.0, index=index, dtype='float64')
    missing = pd.Series(0, index=index, dtype='int64')
    for point in points:
        key = cell_key(point['lat'], point['lon'])
        frame = frames.get(key)
        if frame is None:
            total[:] = float('nan')
            missing[:] = 1
            continue
        series = frame.set_index('date')['precip_mm'].reindex(index)
        weight = float(point['weight'])
        contribution = series * weight
        total = total.add(contribution, fill_value=0.0)
        missing = missing.add(series.isna().astype('int64'), fill_value=0)
    total = total.where(missing == 0)
    return total, (missing > 0).astype('int64')


def build_basin_station(station: Dict[str, Any], frames: Dict[str, pd.DataFrame],
                        start: str, end: str) -> Dict[str, Any]:
    near, near_missing = weighted_series(station.get('near_points') or [], frames, start, end)
    far, far_missing = weighted_series(station.get('far_points') or [], frames, start, end)
    if not station.get('far_points'):
        far = pd.Series(float('nan'), index=near.index, dtype='float64')
        far_missing = pd.Series(1, index=near.index, dtype='int64')
    output = pd.DataFrame({
        'date': near.index,
        'up_near_rain_mm': near.round(3).to_numpy(),
        'up_far_rain_mm': far.round(3).to_numpy(),
        'near_missing': near_missing.to_numpy(),
        'far_missing': far_missing.to_numpy(),
    })
    os.makedirs(UPSTREAM_PARTS, exist_ok=True)
    path = os.path.join(UPSTREAM_PARTS, f"{station['station'].replace(' ', '_')}.csv")
    output.to_csv(path, index=False)
    missing_rate = float(output['near_missing'].mean())
    return {'station': station['station'], 'path': os.path.relpath(path, ROOT),
            'rows': int(len(output)), 'near_missing_rate': round(missing_rate, 4),
            'has_far_band': bool(station.get('far_points')),
            'hybas_id': station.get('hybas_id'),
            'total_up_area_km2': station.get('total_up_area_km2')}


def collect_basins(start: str, end: str, stations: Optional[Sequence[str]] = None,
                   pause: float = 1.0, max_missing_rate: float = MAX_MISSING_RATE,
                   payload_path: str = UPSTREAM_JSON) -> Dict[str, Any]:
    """Collect and aggregate upstream rainfall for every gauge in the mapping."""
    if not os.path.exists(payload_path):
        raise SystemExit(f'{payload_path} not found - run: python hydrobasins_catchment.py')
    with open(payload_path, encoding='utf-8') as handle:
        payload = json.load(handle)
    mapping = payload['stations']
    if stations:
        wanted = {name.lower() for name in stations}
        mapping = {name: value for name, value in mapping.items() if name.lower() in wanted}
    if not mapping:
        raise SystemExit('no matching stations in the upstream mapping')

    coords: Dict[str, Tuple[float, float]] = {}
    for station in mapping.values():
        for point in (station.get('near_points') or []) + (station.get('far_points') or []):
            coords[cell_key(point['lat'], point['lon'])] = (point['lat'], point['lon'])
    print(f'{len(mapping)} gauges, {len(coords)} unique grid cells to cover')
    frames = fetch_cells(sorted(coords), coords, start, end, pause=pause)

    results, failed = [], []
    for name, station in mapping.items():
        summary = build_basin_station(station, frames, start, end)
        results.append(summary)
        if summary['near_missing_rate'] > max_missing_rate:
            failed.append({'station': name, 'near_missing_rate': summary['near_missing_rate'],
                           'reason': f'missing rate above {max_missing_rate:.0%} - '
                                     'not imputed with zeros'})
    report = {
        'mode': 'basins',
        'generated_from': os.path.relpath(payload_path, ROOT),
        'window': [start, end],
        'grid_degrees': GRID_DEGREES,
        'cells_requested': len(coords),
        'cells_available': len(frames),
        'stations_total': len(mapping),
        'stations_written': len(results) - len(failed),
        'stations_failed': failed,
        'max_missing_rate': max_missing_rate,
        'stations': results,
    }
    os.makedirs(os.path.dirname(UPSTREAM_SUMMARY), exist_ok=True)
    with open(UPSTREAM_SUMMARY, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(report, handle, indent=2)
    print(f'wrote {UPSTREAM_SUMMARY}')
    print(f"  cells {len(frames)}/{len(coords)} | stations written "
          f"{report['stations_written']}/{report['stations_total']} | "
          f"failed {len(failed)}")
    for failure in failed[:8]:
        print(f"  FAILED {failure['station']}: {failure['reason']}")
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--mode', choices=['basins', 'radial'], default='basins')
    parser.add_argument('--start', default='2015-01-01')
    parser.add_argument('--end', default='2024-12-31')
    parser.add_argument('--radius', type=float, default=100.0, help='Radial mode only.')
    parser.add_argument('--stations', nargs='*', default=None,
                        help='Basin mode: subset of gauges. Radial mode: first N with --stations N.')
    parser.add_argument('--pause', type=float, default=1.5)
    parser.add_argument('--max-missing-rate', type=float, default=MAX_MISSING_RATE)
    parser.add_argument('--merge-only', action='store_true', help='Radial mode only.')
    args = parser.parse_args(argv)

    if args.mode == 'basins':
        collect_basins(args.start, args.end, args.stations, args.pause,
                       args.max_missing_rate)
        return 0

    if args.merge_only:
        merge()
        return 0
    os.makedirs(PARTS, exist_ok=True)
    limit = None
    if args.stations and all(str(item).isdigit() for item in args.stations):
        limit = int(args.stations[0])
    stations = collector.STATIONS[:limit] if limit else collector.STATIONS
    fetched = 0
    for name, lat, lon, _basin in stations:
        try:
            path, did = build_station(name, lat, lon, args.start, args.end, args.radius, args.pause)
        except Exception as err:
            print(f'{name}: failed ({err})')
            continue
        fetched += did
        print(f'{name}: {"fetched" if did else "cached"} -> {os.path.basename(path)}')
    print(f'{fetched} new gauge(s) fetched')
    merge()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
