"""Resumable, budgeted upstream-rainfall backfill.

`catchment_rainfall.collect_basins` fetches every missing cell in one go, which is fine when
the API cooperates and painful when it rate-limits: the run dies mid-way with nothing printed
(the cell cache survives, but progress is invisible). This driver adds the two things the
free tier needs:

* a per-run request budget, so a run always ends cleanly with an exact ``X/N`` report;
* a 429 cooldown that stops instead of burning the remaining budget on rejected requests.

The cache is the checkpoint: completed cells are written and validated one batch at a time by
``catchment_rainfall.fetch_cells``, so re-running resumes from the first missing cell.

Usage:
    python backfill_upstream.py --max-requests 60 --pause 1.0
    python backfill_upstream.py --stations Gangtok Kolkata --max-requests 20
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.error
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

import catchment_rainfall as rain

ROOT = os.path.dirname(os.path.abspath(__file__))
MAPPING = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')
PARTS = os.path.join(ROOT, 'data', 'dated', 'upstream_rain_parts')
SUMMARY = os.path.join(ROOT, 'data', 'dated', 'upstream_rain_summary.json')


def load_mapping(path: str = MAPPING) -> Dict[str, Dict[str, Any]]:
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)['stations']


def station_cells(station: Dict[str, Any]) -> List[str]:
    keys = []
    for band in ('near_points', 'far_points'):
        for point in station.get(band) or []:
            key = rain.cell_key(point['lat'], point['lon'])
            if key not in keys:
                keys.append(key)
    return keys


def plan(mapping: Dict[str, Dict[str, Any]], start: str, end: str) -> Dict[str, Any]:
    """How many cells are already cached, per station and in total."""
    missing: List[str] = []
    per_station: Dict[str, int] = {}
    for name, station in mapping.items():
        keys = station_cells(station)
        gaps = [key for key in keys if rain.load_cell(key, start, end) is None]
        if gaps:
            per_station[name] = len(gaps)
            missing.extend(gaps)
    unique_missing = sorted(set(missing))
    return {'missing_cells': unique_missing, 'cells_missing': len(unique_missing),
            'stations_missing': per_station,
            'stations_pending': len(per_station), 'stations_total': len(mapping)}


def run(stations: Optional[Sequence[str]] = None, start: str = '2015-01-01',
        end: str = '2024-12-31', max_requests: Optional[int] = None,
        pause: float = 1.0, max_missing_rate: float = rain.MAX_MISSING_RATE) -> Dict[str, Any]:
    mapping = load_mapping()
    if stations:
        wanted = {name.lower() for name in stations}
        mapping = {name: value for name, value in mapping.items() if name.lower() in wanted}

    state = plan(mapping, start, end)
    budget = max_requests if max_requests is not None else 10 ** 6
    print(f"plan: {state['cells_missing']} missing cells across "
          f"{state['stations_pending']}/{state['stations_total']} gauges "
          f"(budget {budget if max_requests else 'unlimited'} requests)")

    coords: Dict[str, Tuple[float, float]] = {}
    for station in mapping.values():
        for point in (station.get('near_points') or []) + (station.get('far_points') or []):
            coords[rain.cell_key(point['lat'], point['lon'])] = (point['lat'], point['lon'])

    pending = [key for key in state['missing_cells'] if key in coords]
    batches = [pending[i:i + rain.BATCH_SIZE] for i in range(0, len(pending), rain.BATCH_SIZE)]
    allowed = min(len(batches), budget // 1)

    fetched_batches, rate_limited = 0, False
    for index, batch in enumerate(batches[:allowed], start=1):
        if fetched_batches >= allowed:
            break
        try:
            rain.fetch_cells(batch, {key: coords[key] for key in batch}, start, end,
                             pause=pause, retries=1)
            gained = sum(1 for key in batch if rain.load_cell(key, start, end) is not None)
            if gained == 0:
                # fetch_cells swallows provider errors, so a batch that stores nothing is the
                # honest signal that we are rate limited: stop instead of burning the budget.
                rate_limited = True
                print('  no cells stored: treating as rate limited, stopping cleanly', flush=True)
                break
            fetched_batches += 1
            remaining = len(batches) - index
            print(f'  batch {index}/{len(batches)} ok ({gained}/{len(batch)} cells stored); '
                  f'{remaining} batch(es) left', flush=True)
        except urllib.error.HTTPError as error:
            if error.code == 429:
                rate_limited = True
                print('  HTTP 429: stopping cleanly, cached cells are kept', flush=True)
                break
            print(f'  batch {index} failed: {error}', flush=True)
        except Exception as error:
            print(f'  batch {index} failed: {type(error).__name__}: {error}', flush=True)
            if isinstance(error, urllib.error.HTTPError) and error.code == 429:
                rate_limited = True
                break

    # rebuild every station whose cells are now complete
    frames: Dict[str, pd.DataFrame] = {}
    written, rejected = [], []
    for name, station in mapping.items():
        keys = station_cells(station)
        cached = {}
        for key in keys:
            try:
                frame = rain.load_cell(key, start, end)
            except ValueError:
                frame = None
            if frame is not None:
                cached[key] = frame
        if len(cached) != len(keys):
            continue
        frames = cached
        summary = rain.build_basin_station(station, frames, start, end)
        if summary['near_missing_rate'] > max_missing_rate:
            rejected.append({'station': name,
                             'near_missing_rate': summary['near_missing_rate']})
        else:
            written.append(summary)

    after = plan(mapping, start, end)
    report = {
        'generated_at': pd.Timestamp.now('UTC').strftime('%Y-%m-%dT%H:%M:%SZ'),
        'window': [start, end],
        'stations_selected': len(mapping),
        'stations_written': len(written),
        'stations_rejected_missingness': rejected,
        'cells_missing_before': state['cells_missing'],
        'cells_missing_after': after['cells_missing'],
        'stations_pending_after': after['stations_pending'],
        'batches_run': fetched_batches,
        'rate_limited': rate_limited,
        'complete': after['stations_pending'] == 0,
    }
    os.makedirs(os.path.dirname(SUMMARY), exist_ok=True)
    previous = {}
    if os.path.exists(SUMMARY):
        try:
            with open(SUMMARY, encoding='utf-8') as handle:
                previous = json.load(handle)
        except json.JSONDecodeError:
            previous = {}
    merged = {**previous, **report}
    # keep this driver's own bookkeeping under one key: the legacy summary uses 'stations'
    # for per-station dicts and must not be rewritten with bare names
    previous_names = set((previous.get('backfill') or {}).get('stations_complete') or [])
    merged['backfill'] = {
        'generated_at': report['generated_at'],
        'stations_complete': sorted(previous_names | {entry['station'] for entry in written}),
        'cells_missing': report['cells_missing_after'],
        'complete': report['complete'],
    }
    with open(SUMMARY, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(merged, handle, indent=2)

    total = len(load_mapping())
    done = total - after['stations_pending']
    print(f"X/62 progress: {done}/{total} gauges have complete upstream cells")
    print(f"  cells missing: {state['cells_missing']} -> {after['cells_missing']}")
    if rate_limited:
        print('  stopped on HTTP 429; re-run when the quota resets')
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--stations', nargs='*', default=None)
    parser.add_argument('--start', default='2015-01-01')
    parser.add_argument('--end', default='2024-12-31')
    parser.add_argument('--max-requests', type=int, default=None,
                        help='Batch budget for this run; stops cleanly when spent.')
    parser.add_argument('--pause', type=float, default=1.0)
    parser.add_argument('--max-missing-rate', type=float, default=rain.MAX_MISSING_RATE)
    args = parser.parse_args(argv)

    report = run(args.stations, args.start, args.end, args.max_requests, args.pause,
                 args.max_missing_rate)
    return 0 if report['complete'] or report['batches_run'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
