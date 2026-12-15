"""Build a dated, station-level training table from free Open-Meteo APIs.

The bundled dataset has no date and no location, so it can only be validated on
random rows. This script collects daily meteorology (Open-Meteo archive) and
modelled river discharge (Open-Meteo Flood API / GloFAS) per river station and
writes a table with the same ten features plus `Date` and `Station`, which makes
an out-of-time and out-of-station split possible.

The label is a documented PROXY: a day counts as a flood day when the modelled
discharge is at or above the station's own 95th percentile. It is not an
observed flood report, so results measure methodology, not real skill.

Usage:
    python build_dated_dataset.py --start 2019-01-01 --end 2024-12-31
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(ROOT, 'data', 'dated')
ARCHIVE_URL = 'https://archive-api.open-meteo.com/v1/archive'
FLOOD_URL = 'https://flood-api.open-meteo.com/v1/flood'
DAILY_ARCHIVE = ('precipitation_sum,soil_moisture_0_to_7cm_mean,temperature_2m_mean,'
                 'relative_humidity_2m_mean,cloud_cover_mean')

STATIONS = [
    # India - Brahmaputra and Barak
    ('Dibrugarh', 27.473, 94.912, 'Brahmaputra'),
    ('Guwahati', 26.165, 91.682, 'Brahmaputra'),
    ('Tezpur', 26.633, 92.800, 'Brahmaputra'),
    ('Jorhat', 26.750, 94.203, 'Brahmaputra'),
    ('Silchar', 24.833, 92.778, 'Barak'),
    # India - Ganga plain
    ('Patna', 25.594, 85.138, 'Ganga'),
    ('Bhagalpur', 25.243, 86.984, 'Ganga'),
    ('Munger', 25.376, 86.474, 'Ganga'),
    ('Varanasi', 25.318, 82.974, 'Ganga'),
    ('Prayagraj', 25.436, 81.846, 'Ganga'),
    ('Kanpur', 26.450, 80.332, 'Ganga'),
    ('Farrukhabad', 27.383, 79.583, 'Ganga'),
    ('Haridwar', 29.946, 78.164, 'Ganga'),
    ('Rishikesh', 30.087, 78.267, 'Ganga'),
    ('Dehradun', 30.317, 78.032, 'Ganga'),
    # India - Yamuna
    ('Delhi', 28.613, 77.209, 'Yamuna'),
    ('Agra', 27.177, 78.021, 'Yamuna'),
    ('Mathura', 27.492, 77.673, 'Yamuna'),
    # India - Mahanadi and east coast
    ('Cuttack', 20.462, 85.883, 'Mahanadi'),
    ('Sambalpur', 21.467, 83.981, 'Mahanadi'),
    ('Bhubaneswar', 20.296, 85.825, 'Mahanadi'),
    ('Raipur', 21.251, 81.629, 'Mahanadi'),
    # India - Krishna, Godavari and peninsular east
    ('Vijayawada', 16.507, 80.648, 'Krishna'),
    ('Hyderabad', 17.385, 78.486, 'Musi'),
    ('Nashik', 19.997, 73.789, 'Godavari'),
    ('Nanded', 19.153, 77.321, 'Godavari'),
    ('Rajahmundry', 17.005, 81.777, 'Godavari'),
    ('Nagpur', 21.146, 79.088, 'Wainganga'),
    ('Chennai', 13.083, 80.270, 'Adyar'),
    ('Puducherry', 11.913, 79.814, 'Gingee'),
    # India - west coast
    ('Surat', 21.170, 72.831, 'Tapi'),
    ('Ahmedabad', 23.023, 72.571, 'Sabarmati'),
    ('Vadodara', 22.307, 73.181, 'Mahi'),
    ('Mumbai', 19.076, 72.877, 'Mithi'),
    ('Pune', 18.520, 73.857, 'Mula-Mutha'),
    ('Panaji', 15.491, 73.827, 'Mandovi'),
    # India - Kerala and Tamil Nadu
    ('Kochi', 9.931, 76.267, 'Periyar'),
    ('Aluva', 10.100, 76.357, 'Periyar'),
    ('Thrissur', 10.527, 76.214, 'Kerala'),
    ('Coimbatore', 11.017, 76.956, 'Noyyal'),
    ('Bengaluru', 12.972, 77.594, 'Cauvery'),
    ('Mysuru', 12.295, 76.639, 'Cauvery'),
    ('Hogenakkal', 11.934, 77.900, 'Cauvery'),
    # India - Himalaya and northwest
    ('Srinagar', 34.084, 74.797, 'Jhelum'),
    ('Jammu', 32.727, 74.857, 'Tawi'),
    ('Ludhiana', 30.901, 75.857, 'Sutlej'),
    ('Amritsar', 31.634, 74.872, 'Ravi'),
    ('Chandigarh', 30.733, 76.779, 'Ghaggar'),
    ('Shimla', 31.104, 77.173, 'Sutlej'),
    # India - central
    ('Bhopal', 23.259, 77.413, 'Betwa'),
    ('Indore', 22.719, 75.857, 'Khan'),
    ('Jabalpur', 23.181, 79.986, 'Narmada'),
    # India - east and northeast hills
    ('Ranchi', 23.344, 85.309, 'Subarnarekha'),
    ('Jamshedpur', 22.804, 86.203, 'Subarnarekha'),
    ('Imphal', 24.817, 93.937, 'Imphal'),
    ('Shillong', 25.578, 91.893, 'Umiam'),
    ('Agartala', 23.831, 91.286, 'Haora'),
    ('Aizawl', 23.727, 92.718, 'Tlawng'),
    ('Kohima', 25.675, 94.108, 'Dhansiri'),
    ('Gangtok', 27.331, 88.613, 'Teesta'),
    ('Itanagar', 27.084, 93.605, 'Subansiri'),
    # Added in Task #5 to close the last unsupported states (Haryana, Rajasthan, West Bengal)
    ('Karnal', 29.690, 76.990, 'Yamuna'),
    ('Kota', 25.210, 75.860, 'Chambal'),
    ('Kolkata', 22.570, 88.360, 'Hooghly'),
    # Monsoon-belt neighbours, same hydrology and units
    ('Dhaka', 23.810, 90.412, 'Buriganga'),
    ('Sylhet', 24.894, 91.869, 'Surma'),
    ('Chittagong', 22.357, 91.783, 'Karnaphuli'),
    ('Kathmandu', 27.717, 85.324, 'Bagmati'),
    ('Lahore', 31.549, 74.343, 'Ravi'),
    ('Karachi', 24.861, 67.010, 'Indus'),
    ('Yangon', 16.866, 96.195, 'Yangon'),
    ('Bangkok', 13.756, 100.502, 'Chao Phraya'),
    ('Colombo', 6.927, 79.861, 'Kelani'),
]
FLOOD_PERCENTILE = 95.0


def fetch(url, params, attempts=5):
    """GET with polite retries; the free tier rate-limits bursts with HTTP 429."""
    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(f'{url}?{query}', headers={'User-Agent': 'RisingWaters/2.0'})
    wait = 5
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as err:
            if err.code == 429:
                paused = 45 if attempt < attempts else 0
                print(f'  rate limited, pausing {paused}s (attempt {attempt}/{attempts})', flush=True)
                time.sleep(paused)
                continue
            if attempt == attempts:
                raise
            print(f'  retry {attempt}/{attempts - 1} after {err}', flush=True)
            time.sleep(wait)
            wait *= 2
        except Exception as err:
            if attempt == attempts:
                raise
            print(f'  retry {attempt}/{attempts - 1} after {err}', flush=True)
            time.sleep(wait)
            wait *= 2
    return None


def station_frame(name, lat, lon, basin, start, end):
    archive = fetch(ARCHIVE_URL, {
        'latitude': lat, 'longitude': lon, 'start_date': start, 'end_date': end,
        'daily': DAILY_ARCHIVE, 'timezone': 'UTC'})
    flood = fetch(FLOOD_URL, {
        'latitude': lat, 'longitude': lon, 'start_date': start, 'end_date': end,
        'daily': 'river_discharge'})

    daily = archive.get('daily') or {}
    discharge = flood.get('daily') or {}
    if not daily.get('time') or not discharge.get('time'):
        raise RuntimeError(f'{name}: empty response')

    frame = pd.DataFrame({
        'Date': pd.to_datetime(daily['time']),
        'precip': pd.to_numeric(pd.Series(daily.get('precipitation_sum')), errors='coerce'),
        'soil': pd.to_numeric(pd.Series(daily.get('soil_moisture_0_to_7cm_mean')), errors='coerce'),
        'temp': pd.to_numeric(pd.Series(daily.get('temperature_2m_mean')), errors='coerce'),
        'humidity': pd.to_numeric(pd.Series(daily.get('relative_humidity_2m_mean')), errors='coerce'),
        'cloud': pd.to_numeric(pd.Series(daily.get('cloud_cover_mean')), errors='coerce'),
        'discharge': pd.to_numeric(pd.Series(discharge.get('river_discharge')), errors='coerce'),
    })
    frame['Station'] = name
    frame['Basin'] = basin
    return frame


def add_features(frame):
    """Turn daily observations into the ten features the app expects."""
    if 'Date' in frame.columns:
        frame = frame.sort_values('Date').set_index('Date').copy()
    else:
        frame = frame.sort_index().copy()
    frame['precip'] = frame['precip'].fillna(frame['precip'].median())
    frame['discharge'] = frame['discharge'].interpolate(limit_direction='both')

    # Rainfall windows accumulated day by day (min_periods keeps partial years honest).
    frame['annual_rain'] = frame['precip'].rolling('365D', min_periods=90).sum()
    frame['seasonal_rain'] = frame['precip'].rolling('90D', min_periods=30).sum()
    frame['soil_moisture'] = frame['soil'] * 100.0

    # No free public gauge stage feed exists, so stage is a monotone rating-curve
    # proxy of discharge: it preserves ordering, not absolute metres.
    q = frame['discharge'].clip(lower=0.01)
    stage = q.pow(0.35) * 0.35
    frame['river_stage_proxy'] = stage.clip(upper=20.0)
    # Hydrological memory: floods depend on the recent past, not just today's state.
    frame['rain_3d'] = frame['precip'].rolling('3D', min_periods=1).sum()
    frame['rain_7d'] = frame['precip'].rolling('7D', min_periods=1).sum()
    stage_rise = frame['river_stage_proxy'] - frame['river_stage_proxy'].shift(1)
    frame['stage_rise_24h'] = stage_rise.fillna(0.0).clip(-5.0, 5.0)
    # Memory relative to the gauge's own climate: 60 mm in 3 days is a flood in
    # Rajasthan and routine in Assam, so raw millimetres do not travel.
    normal_3d = frame['annual_rain'] / 365.25 * 3.0
    normal_7d = frame['annual_rain'] / 365.25 * 7.0
    frame['rain3_ratio'] = (frame['rain_3d'] / normal_3d.replace(0, pd.NA)).clip(0, 20).fillna(0.0)
    frame['rain7_ratio'] = (frame['rain_7d'] / normal_7d.replace(0, pd.NA)).clip(0, 20).fillna(0.0)
        # Reservoir fullness proxy: today's discharge against the trailing annual peak.
    trailing_peak = q.rolling('365D', min_periods=60).max()
    frame['reservoir_proxy'] = (100.0 * q / trailing_peak.replace(0, pd.NA)).clip(0, 120)
    # No drainage inventory per station: a constant, so the model learns to ignore it.
    frame['drainage_proxy'] = 55.0

    return frame


def merge_parts(output_path=None, include_deep=False):
    """Rebuild the station-day dataset from the per-station parts, no network.

    Kept separate from collection so a fresh dataset can be rebuilt in CI without
    touching the rate-limited API.
    """
    parts_dir = os.path.join(ROOT, 'data', 'dated', 'parts')
    if not os.path.isdir(parts_dir):
        raise SystemExit(f'no collected parts at {parts_dir}')
    files: list[str] = []
    if not include_deep:  # production: flat legacy parts + the per-station chunk folders
        files = [os.path.join(parts_dir, name) for name in sorted(os.listdir(parts_dir))
                 if name.endswith('.csv')]
        files += sorted(glob.glob(os.path.join(parts_dir, '*', '*.csv')))
    else:
        deep_dir = os.path.join(ROOT, 'data', 'dated', 'parts_deep')
        files = sorted(glob.glob(os.path.join(deep_dir, '*', '*.csv')))
    if not files:
        raise SystemExit(f'no station parts in {parts_dir}')
    if not files:
        raise SystemExit(f'no station parts in {parts_dir}')
    frames = []
    for path in files:
        chunk = pd.read_csv(path, parse_dates=['Date'])
        station = str(chunk['Station'].iloc[0]) if len(chunk) else os.path.basename(path)
        validate_chunk(chunk, station, os.path.basename(path), max_missing=None)
        frames.append(chunk)
    daily = pd.concat(frames, ignore_index=True)
    labelled = []
    for _station, group in daily.groupby('Station'):
        group = add_features(group)
        cutoff = group['discharge'].quantile(FLOOD_PERCENTILE / 100.0)
        group['Target'] = (group['discharge'] >= cutoff).astype(int)
        labelled.append(group)
    data = pd.concat(labelled).reset_index()
    output = pd.DataFrame({
        'Date': data['Date'].dt.strftime('%Y-%m-%d'),
        'Station': data['Station'], 'Basin': data['Basin'],
        'Annual Rainfall': data['annual_rain'].round(1),
        'Seasonal Rainfall': data['seasonal_rain'].round(1),
        'Cloud Cover': data['cloud'].round(1), 'Humidity': data['humidity'].round(1),
        'Temperature': data['temp'].round(1),
        'River Water Level': data['river_stage_proxy'].round(2),
        'Drainage Capacity': data['drainage_proxy'].round(1),
        'Water Flow': data['discharge'].round(1),
        'Reservoir Level': data['reservoir_proxy'].round(1),
        'Soil Moisture': data['soil_moisture'].round(1),
        'Rain 3 Days': data['rain_3d'].round(1), 'Rain 7 Days': data['rain_7d'].round(1),
        'Stage Rise 24h': data['stage_rise_24h'].round(2),
        'Rain 3 Day Ratio': data['rain3_ratio'].round(2),
        'Rain 7 Day Ratio': data['rain7_ratio'].round(2),
        'Target': data['Target'],
    }).dropna(subset=[name for name in
                      ('Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity',
                       'Temperature', 'River Water Level', 'Water Flow', 'Reservoir Level',
                       'Soil Moisture', 'Rain 3 Days', 'Rain 7 Days', 'Stage Rise 24h')])
    destination = output_path or os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
    output.to_csv(destination, index=False)
    print(f'merged {len(files)} station parts into {len(output):,} station-days -> {destination}')
    return output



PART_SOURCES = ('archive', 'flood')


class ChunkValidationError(RuntimeError):
    """A station chunk broke the schema. Never written, never silently repaired."""


REQUIRED_CHUNK_COLUMNS = ('Date', 'Station', 'Basin', 'precip', 'soil', 'temp',
                          'humidity', 'cloud', 'discharge')
CHUNK_BOUNDS = {
    'precip': (0.0, 2000.0),      # mm/day
    'discharge': (0.0, 1_000_000.0),  # m3/s at the widest river mouth
    'temp': (-60.0, 60.0),
    'humidity': (0.0, 100.0),
    'cloud': (0.0, 100.0),
    'soil': (0.0, 1.5),           # volumetric m3/m3
}
PRODUCTION_START_YEAR = 2015
DECADE_SPAN = 10


def chunk_bounds(start_year: int, end_year: int) -> list[tuple[str, int, int]]:
    """Split [start_year, end_year] into decade-aligned chunks: 2015-2019, 2020-2024."""
    if start_year > end_year:
        raise ValueError(f'start year {start_year} after end year {end_year}')
    chunks: list[tuple[str, int, int]] = []
    cursor = start_year
    while cursor <= end_year:
        boundary = (cursor // DECADE_SPAN + 1) * DECADE_SPAN
        chunk_end = min(boundary - 1, end_year)
        chunks.append((f'{cursor}-{chunk_end}', cursor, chunk_end))
        cursor = chunk_end + 1
    return chunks


def validate_chunk(frame, station: str, label: str,
                   max_missing: float | None = None) -> dict:
    """Validate one chunk and return its missingness report. Raises, never repairs."""
    missing_columns = [name for name in REQUIRED_CHUNK_COLUMNS if name not in frame.columns]
    if missing_columns:
        raise ChunkValidationError(
            f'{station} {label}: missing columns {", ".join(missing_columns)}')
    if frame.empty:
        raise ChunkValidationError(f'{station} {label}: empty chunk')

    dates = pd.to_datetime(frame['Date'], errors='coerce')
    if dates.isna().any():
        bad = int(dates.isna().sum())
        raise ChunkValidationError(f'{station} {label}: {bad} unparseable dates')
    if dates.duplicated().any():
        raise ChunkValidationError(
            f'{station} {label}: {int(dates.duplicated().sum())} duplicate dates')
    if not dates.is_monotonic_increasing:
        raise ChunkValidationError(f'{station} {label}: dates are not monotonic')

    report = {'rows': int(len(frame)), 'start': str(dates.min().date()),
              'end': str(dates.max().date()), 'missing_rate': {}}
    for column, (low, high) in CHUNK_BOUNDS.items():
        values = pd.to_numeric(frame[column], errors='coerce')
        finite = values.dropna()
        if len(finite):
            if (finite < low).any() or (finite > high).any():
                worst = float(finite.min() if (finite < low).any() else finite.max())
                raise ChunkValidationError(
                    f'{station} {label}: {column} outside [{low}, {high}] '
                    f'(offending value {worst}) - refusing to write corrupt data')
        rate = round(float(values.isna().mean()), 4)
        report['missing_rate'][column] = rate
        if max_missing is not None and column in ('precip', 'discharge') \
                and rate > max_missing:
            raise ChunkValidationError(
                f'{station} {label}: {column} missing for {rate:.1%} of days '
                f'(threshold {max_missing:.0%}) - nothing was zero-filled')
    return report


def part_path(station: str, label: str, deep: bool = False) -> str:
    """parts/<Station>/<label>.csv for production, parts_deep/<Station>/... for history."""
    folder = 'parts_deep' if deep else 'parts'
    return os.path.join(OUT_DIR, folder, station.replace(' ', '_'), f'{label}.csv')


def legacy_part_path(station: str) -> str:
    return os.path.join(OUT_DIR, 'parts', f'{station.replace(" ", "_")}.csv')


def chunk_already_collected(station: str, label: str, deep: bool = False,
                            start: str = '', end: str = '') -> bool:
    """A flat legacy part covers 2015-2024, so it satisfies any chunk inside that span."""
    if os.path.exists(part_path(station, label, deep)):
        return True
    legacy = legacy_part_path(station)
    if deep or not os.path.exists(legacy):
        return False
    try:
        existing = pd.read_csv(legacy, usecols=['Date'], parse_dates=['Date'])
    except Exception:
        return False
    if existing.empty:
        return False
    return str(existing['Date'].min().date()) <= start and str(existing['Date'].max().date()) >= end


def load_manifest(path: str | None = None) -> dict:
    path = path or os.path.join(OUT_DIR, 'collection_manifest.json')
    if not os.path.exists(path):
        return {'generated_at': None, 'stations': {}}
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def save_manifest(manifest: dict, path: str | None = None) -> str:
    path = path or os.path.join(OUT_DIR, 'collection_manifest.json')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    manifest['generated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
    return path


def collect_chunks(stations=None, start_year: int = PRODUCTION_START_YEAR,
                   end_year: int | None = None, pause: float = 1.2,
                   max_requests: int | None = None, force: bool = False,
                   max_missing: float | None = 0.35,
                   manifest_path: str | None = None) -> dict:
    """Collect decade chunks within a request budget. Returns an exact run summary."""
    end_year = end_year or date.today().year
    selected = [row for row in STATIONS
                if stations is None or row[0].lower() in {name.strip().lower()
                                                          for name in stations}]
    unknown = [name for name in (stations or [])
               if name.strip().lower() not in {row[0].lower() for row in STATIONS}]
    if unknown:
        raise SystemExit(f'unknown station(s): {", ".join(unknown)}')
    if not selected:
        raise SystemExit('no stations selected')

    deep = start_year < PRODUCTION_START_YEAR
    manifest = load_manifest(manifest_path)
    stations_manifest = manifest.setdefault('stations', {})

    pending: list[tuple[str, str, int, int]] = []
    for name, _lat, _lon, _basin in selected:
        for label, first, last in chunk_bounds(start_year, end_year):
            if chunk_already_collected(name, label, deep, f'{first}-01-01', f'{last}-12-31'):
                continue
            pending.append((name, label, first, last))

    if not pending:
        print(f'all requested chunks already collected ({start_year}-{end_year})')
        save_manifest(manifest, manifest_path)
        return {'collected': 0, 'skipped': len(selected), 'remaining_chunks': 0,
                'requests_used': 0, 'failures': []}

    budget = max_requests if max_requests is not None else 10 ** 9
    spent = 0
    failures: list[dict] = []
    done = 0
    remaining = list(pending)

    for name, label, first, last in pending:
        cost = 2  # archive + flood
        if spent + cost > budget:
            print(f'request budget ({budget}) reached; {len(remaining)} chunk(s) left uncollected',
                  flush=True)
            break
        print(f'[{done + 1}] {name} {label} ({first}-{last}) ...', flush=True)
        start_iso, end_iso = f'{first}-01-01', f'{last}-12-31'
        try:
            lat, lon, basin = next((row[1], row[2], row[3]) for row in STATIONS
                                   if row[0] == name)
            frame = station_frame(name, lat, lon, basin, start_iso, end_iso)
            spent += cost
            report = validate_chunk(frame, name, label, max_missing)
        except ChunkValidationError as error:
            spent += cost
            failures.append({'station': name, 'chunk': label, 'reason': str(error)})
            print(f'  REJECTED: {error}', flush=True)
            stations_manifest.setdefault(name, {}).setdefault('chunks', {})[label] = {
                'status': 'rejected', 'reason': str(error)}
            save_manifest(manifest, manifest_path)
            remaining.remove((name, label, first, last))
            continue
        except Exception as error:  # network/API failure: keep the chunk pending
            spent += cost
            failures.append({'station': name, 'chunk': label, 'reason': str(error)})
            print(f'  failed (will retry next run): {error}', flush=True)
            time.sleep(pause)
            continue

        destination = part_path(name, label, deep)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        frame.to_csv(destination, index=False)
        stations_manifest.setdefault(name, {})['chunks'] = {
            **stations_manifest.get(name, {}).get('chunks', {}),
            label: {'status': 'collected', 'path': os.path.relpath(destination, ROOT),
                    'source': 'archive-api.open-meteo.com+flood-api.open-meteo.com',
                    'fetched_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                    **report}}
        save_manifest(manifest, manifest_path)
        done += 1
        remaining.remove((name, label, first, last))
        time.sleep(pause)

    save_manifest(manifest, manifest_path)
    return {'collected': done, 'skipped': len(selected) * len(
        chunk_bounds(start_year, end_year)) - len(pending), 'remaining_chunks': len(remaining),
        'requests_used': spent, 'budget': budget, 'failures': failures, 'deep': deep}


def build(start: str, end: str, pause: float = 1.2, force: bool = False):
    """Collect then rebuild the 2015-2024 production table."""
    summary = collect_chunks(start_year=int(start[:4]), end_year=int(end[:4]), pause=pause,
                             force=force)
    if not summary['collected'] and not summary['skipped']:
        raise SystemExit('No station data collected; check network access.')
    return merge_parts()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--merge-only', action='store_true',
                        help='Rebuild the dataset from stored parts without calling the API.')
    parser.add_argument('--start', default=None, help='ISO start date (legacy flag).')
    parser.add_argument('--end', default=None, help='ISO end date (legacy flag).')
    parser.add_argument('--start-year', type=int, default=PRODUCTION_START_YEAR,
                        help='First year to collect (1940+ for deep history).')
    parser.add_argument('--end-year', type=int, default=None)
    parser.add_argument('--stations', default=None,
                        help='Comma-separated station names to collect.')
    parser.add_argument('--max-requests', type=int, default=None,
                        help='Stop cleanly once this many API requests have been spent.')
    parser.add_argument('--max-missing', type=float, default=0.35,
                        help='Reject a chunk whose precip/discharge missingness exceeds this.')
    parser.add_argument('--pause', type=float, default=1.2,
                        help='Seconds between chunks; the free tier rate-limits bursts.')
    parser.add_argument('--force', action='store_true', help='Re-download stored chunks.')
    parser.add_argument('--include-deep', action='store_true',
                        help='Merge parts_deep (pre-2015) into flood_dated_deep.csv.')
    args = parser.parse_args()

    if args.merge_only:
        if args.include_deep:
            merge_parts(output_path=os.path.join(OUT_DIR, 'flood_dated_deep.csv'),
                        include_deep=True)
        else:
            merge_parts()
        return

    start_year = args.start_year
    end_year = args.end_year
    if args.start:
        start_year = int(args.start[:4])
    if args.end:
        end_year = int(args.end[:4])
    stations = [name for name in (args.stations or '').split(',') if name.strip()] or None

    summary = collect_chunks(stations=stations, start_year=start_year, end_year=end_year,
                             pause=args.pause, max_requests=args.max_requests,
                             force=args.force, max_missing=args.max_missing)
    print(f"collected {summary['collected']} chunk(s), {summary['remaining_chunks']} left, "
          f"{summary['requests_used']} request(s) used")
    if summary['failures']:
        print(f"{len(summary['failures'])} failure(s) recorded in collection_manifest.json")
    if summary['deep']:
        print('deep history written under data/dated/parts_deep (never merged into production)')
    if not summary['remaining_chunks'] and not summary['deep']:
        merge_parts()


if __name__ == '__main__':
    main()
