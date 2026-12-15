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
import argparse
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


def collect_parts(start, end, pause, force=False):
    """Fetch each station to its own file so an interrupted run resumes where it stopped."""
    parts_dir = os.path.join(OUT_DIR, 'parts')
    os.makedirs(parts_dir, exist_ok=True)
    collected = 0
    for index, (name, lat, lon, basin) in enumerate(STATIONS, start=1):
        part_path = os.path.join(parts_dir, f'{name.replace(" ", "_")}.csv')
        if os.path.exists(part_path) and not force:
            print(f'[{index}/{len(STATIONS)}] {name}: already collected', flush=True)
            collected += 1
            continue
        print(f'[{index}/{len(STATIONS)}] collecting {name} ({basin}) ...', flush=True)
        try:
            frame = station_frame(name, lat, lon, basin, start, end)
            frame.to_csv(part_path, index=False)
            collected += 1
        except Exception as err:
            print(f'  skipped {name}: {err}', flush=True)
        time.sleep(pause)
    return collected


def build(start, end, pause=1.2, force=False):
    collected = collect_parts(start, end, pause, force=force)
    if not collected:
        raise SystemExit('No station data collected; check network access.')

    parts_dir = os.path.join(OUT_DIR, 'parts')
    files = sorted(os.path.join(parts_dir, f) for f in os.listdir(parts_dir) if f.endswith('.csv'))
    frames = [pd.read_csv(path, parse_dates=['Date']) for path in files]
    daily = pd.concat(frames, ignore_index=True)
    labelled = []
    for station, group in daily.groupby('Station'):
        group = add_features(group)
        cutoff = group['discharge'].quantile(FLOOD_PERCENTILE / 100.0)
        group['Target'] = (group['discharge'] >= cutoff).astype(int)
        labelled.append(group)
    data = pd.concat(labelled).reset_index()

    output = pd.DataFrame({
        'Date': data['Date'].dt.strftime('%Y-%m-%d'),
        'Station': data['Station'],
        'Basin': data['Basin'],
        'Annual Rainfall': data['annual_rain'].round(1),
        'Seasonal Rainfall': data['seasonal_rain'].round(1),
        'Cloud Cover': data['cloud'].round(1),
        'Humidity': data['humidity'].round(1),
        'Temperature': data['temp'].round(1),
        'River Water Level': data['river_stage_proxy'].round(2),
        'Drainage Capacity': data['drainage_proxy'].round(1),
        'Water Flow': data['discharge'].round(1),
        'Reservoir Level': data['reservoir_proxy'].round(1),
        'Soil Moisture': data['soil_moisture'].round(1),
        'Rain 3 Days': data['rain_3d'].round(1),
        'Rain 7 Days': data['rain_7d'].round(1),
        'Stage Rise 24h': data['stage_rise_24h'].round(2),
        'Target': data['Target'],
    }).dropna(subset=['Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity',
                      'Temperature', 'River Water Level', 'Water Flow', 'Reservoir Level',
                      'Soil Moisture'])

    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, 'flood_dated.csv')
    output.to_csv(path, index=False)
    print(f'\nwrote {path}: {len(output)} rows, {output.Station.nunique()} stations, '
          f'{output.Date.min()} .. {output.Date.max()}, flood-proxy rate {output.Target.mean():.3f}')
    return path


def merge_parts(output_path=None):
    """Rebuild the station-day dataset from the per-station parts, no network.

    Kept separate from collection so a fresh dataset can be rebuilt in CI without
    touching the rate-limited API.
    """
    parts_dir = os.path.join(ROOT, 'data', 'dated', 'parts')
    if not os.path.isdir(parts_dir):
        raise SystemExit(f'no collected parts at {parts_dir}')
    files = sorted(os.path.join(parts_dir, name) for name in os.listdir(parts_dir)
                   if name.endswith('.csv'))
    if not files:
        raise SystemExit(f'no station parts in {parts_dir}')
    daily = pd.concat([pd.read_csv(path, parse_dates=['Date']) for path in files],
                      ignore_index=True)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--merge-only', action='store_true',
                        help='Rebuild the dataset from stored parts without calling the API.')
    parser.add_argument('--start', default='2019-01-01')
    parser.add_argument('--end', default=str(date.today()))
    parser.add_argument('--pause', type=float, default=1.2,
                        help='Seconds between stations; the free tier rate-limits bursts.')
    parser.add_argument('--force', action='store_true', help='Re-download stations already stored.')
    args = parser.parse_args()
    if args.merge_only:
        merge_parts()
        return
    build(args.start, args.end, pause=args.pause, force=args.force)


if __name__ == '__main__':
    main()
