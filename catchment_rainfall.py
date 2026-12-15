"""Sample rainfall over a gauge's catchment, not just at the gauge.

A river responds to rain over its whole basin: a gauge can stay dry while 100 km
upstream gets 200 mm. This script samples a small cross of points around each
gauge (centre plus north, east, south and west at --radius km) from the Open-Meteo
archive API and writes the areal mean next to the point value.

    python catchment_rainfall.py --stations 8          # pilot
    python catchment_rainfall.py                       # all gauges

Resumable: each finished gauge is stored as its own CSV in data/dated/catchment_parts/.
"""
import argparse
import csv
import json
import os
import time
import urllib.error
import urllib.request

import build_dated_dataset as collector

ROOT = os.path.dirname(os.path.abspath(__file__))
PARTS = os.path.join(ROOT, 'data', 'dated', 'catchment_parts')
OUTPUT = os.path.join(ROOT, 'data', 'dated', 'catchment_rain.csv')
ARCHIVE = 'https://archive-api.open-meteo.com/v1/archive'


def sample_points(lat, lon, radius_km):
    """Centre plus four compass points, roughly radius_km away."""
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * max(0.2, abs(__import__('math').cos(__import__('math').radians(lat)))))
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
            with urllib.request.urlopen(request, timeout=90) as response:
                payload = json.loads(response.read().decode('utf-8'))
            return payload if isinstance(payload, list) else [payload]
        except (urllib.error.URLError, TimeoutError) as err:
            if attempt == retries:
                raise
            print(f'  retry {attempt} after {err}; sleeping {delay:.0f}s')
            time.sleep(delay)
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
        columns.append([0.0 if value is None else float(value) for value in values])
    with open(destination, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['Date', 'Station', 'rain_point', 'rain_areal'])
        for index, day in enumerate(dates):
            point = columns[0][index]
            areal = sum(column[index] for column in columns) / len(columns)
            writer.writerow([day, name, round(point, 2), round(areal, 2)])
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', default='2015-01-01')
    parser.add_argument('--end', default='2024-12-31')
    parser.add_argument('--radius', type=float, default=100.0, help='Sample radius in km.')
    parser.add_argument('--stations', type=int, default=None, help='Only the first N gauges.')
    parser.add_argument('--pause', type=float, default=1.5)
    parser.add_argument('--merge-only', action='store_true')
    args = parser.parse_args()

    if args.merge_only:
        merge()
        return

    os.makedirs(PARTS, exist_ok=True)
    stations = collector.STATIONS[:args.stations] if args.stations else collector.STATIONS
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


if __name__ == '__main__':
    main()
