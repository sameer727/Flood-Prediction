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
    ('Dibrugarh', 27.473, 94.912, 'Brahmaputra'),
    ('Guwahati', 26.165, 91.682, 'Brahmaputra'),
    ('Patna', 25.594, 85.138, 'Ganga'),
    ('Bhagalpur', 25.243, 86.984, 'Ganga'),
    ('Varanasi', 25.318, 82.974, 'Ganga'),
    ('Prayagraj', 25.436, 81.846, 'Ganga'),
    ('Kanpur', 26.450, 80.332, 'Ganga'),
    ('Delhi', 28.613, 77.209, 'Yamuna'),
    ('Cuttack', 20.462, 85.883, 'Mahanadi'),
    ('Vijayawada', 16.507, 80.648, 'Krishna'),
    ('Nashik', 19.997, 73.789, 'Godavari'),
    ('Surat', 21.170, 72.831, 'Tapi'),
    ('Aluva', 10.100, 76.357, 'Periyar'),
]
FLOOD_PERCENTILE = 95.0


def fetch(url, params, attempts=3):
    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(f'{url}?{query}', headers={'User-Agent': 'RisingWaters/2.0'})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode('utf-8'))
        except Exception as err:
            if attempt == attempts:
                raise
            print(f'  retry {attempt}/{attempts - 1} after {err}')
            time.sleep(2 * attempt)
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
    # Reservoir fullness proxy: today's discharge against the trailing annual peak.
    trailing_peak = q.rolling('365D', min_periods=60).max()
    frame['reservoir_proxy'] = (100.0 * q / trailing_peak.replace(0, pd.NA)).clip(0, 120)
    # No drainage inventory per station: a constant, so the model learns to ignore it.
    frame['drainage_proxy'] = 55.0

    return frame


def build(start, end):
    frames = []
    for name, lat, lon, basin in STATIONS:
        print(f'collecting {name} ({basin}) ...', flush=True)
        try:
            frames.append(station_frame(name, lat, lon, basin, start, end))
        except Exception as err:
            print(f'  skipped {name}: {err}')
        time.sleep(0.4)

    if not frames:
        raise SystemExit('No station data collected; check network access.')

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', default='2019-01-01')
    parser.add_argument('--end', default=str(date.today()))
    args = parser.parse_args()
    build(args.start, args.end)


if __name__ == '__main__':
    main()
