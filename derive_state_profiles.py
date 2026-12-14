"""Derive per-state starting profiles from the collected station-day dataset.

Finds the river station nearest each state's centroid in data/dated/, then takes
that station's stressed-day quantile (75th percentile by default) for every model
feature. The prediction form then starts from real observations instead of a
rainfall formula.

Usage: python derive_state_profiles.py [--quantile 0.75]
Output: data/dated/state_profiles.json
"""
import argparse
import json
import math
import os

import pandas as pd

import build_dated_dataset as collector

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data', 'dated', 'flood_dated.csv')
OUT = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')
FEATURE_COLUMNS = [
    'Annual Rainfall', 'Seasonal Rainfall', 'Cloud Cover', 'Humidity', 'Temperature',
    'River Water Level', 'Drainage Capacity', 'Water Flow', 'Reservoir Level', 'Soil Moisture',
]

# Same limits the prediction form and API enforce, so a derived profile can never
# be a value the endpoint would reject.
FEATURE_BOUNDS = {
    'Annual Rainfall': (0.0, 10000.0), 'Seasonal Rainfall': (0.0, 10000.0),
    'Cloud Cover': (0.0, 100.0), 'Humidity': (0.0, 100.0), 'Temperature': (-30.0, 65.0),
    'River Water Level': (0.0, 40.0), 'Drainage Capacity': (0.0, 100.0),
    'Water Flow': (0.0, 250000.0), 'Reservoir Level': (0.0, 120.0), 'Soil Moisture': (0.0, 100.0),
}


def clamp(value, low, high):
    return max(low, min(high, value))


STATE_CENTROIDS = {
    'Andhra Pradesh': (15.91, 79.74), 'Arunachal Pradesh': (28.22, 94.73), 'Assam': (26.20, 92.94),
    'Bihar': (25.10, 85.31), 'Chhattisgarh': (21.28, 81.87), 'Delhi': (28.61, 77.21),
    'Goa': (15.30, 74.12), 'Gujarat': (22.26, 71.19), 'Haryana': (29.06, 76.09),
    'Himachal Pradesh': (31.10, 77.17), 'Jammu & Kashmir': (33.78, 76.58), 'Jharkhand': (23.61, 85.28),
    'Karnataka': (15.32, 75.71), 'Kerala': (10.85, 76.27), 'Madhya Pradesh': (22.97, 78.66),
    'Maharashtra': (19.75, 75.71), 'Manipur': (24.66, 93.91), 'Meghalaya': (25.47, 91.37),
    'Mizoram': (23.16, 92.94), 'Nagaland': (26.16, 94.56), 'Odisha': (20.95, 85.10),
    'Punjab': (31.15, 75.34), 'Rajasthan': (27.02, 74.22), 'Sikkim': (27.53, 88.51),
    'Tamil Nadu': (11.13, 78.66), 'Telangana': (18.11, 79.02), 'Tripura': (23.94, 91.99),
    'Uttar Pradesh': (26.85, 80.91), 'Uttarakhand': (30.07, 79.02), 'West Bengal': (22.99, 87.86),
}


def distance_km(lat_a, lon_a, lat_b, lon_b):
    radius = 6371.0
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    delta_phi = math.radians(lat_b - lat_a)
    delta_lambda = math.radians(lon_b - lon_a)
    half_phi = math.sin(delta_phi / 2.0)
    half_lambda = math.sin(delta_lambda / 2.0)
    haversine = half_phi * half_phi + math.cos(phi_a) * math.cos(phi_b) * half_lambda * half_lambda
    return 2.0 * radius * math.asin(math.sqrt(haversine))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--quantile', type=float, default=0.95,
                        help='Day percentile used for the starting values '
                             '(0.95 = stressed day, the useful default for a warning form).')
    parser.add_argument('--max-distance-km', type=float, default=350.0,
                        help='Skip a state when its nearest gauge is farther than this.')
    args = parser.parse_args()

    if not os.path.exists(DATA):
        raise SystemExit('data/dated/flood_dated.csv not found; run build_dated_dataset.py first.')
    frame = pd.read_csv(DATA)

    coords = {name: (lat, lon) for name, lat, lon, _basin in collector.STATIONS}
    available = [station for station in frame['Station'].unique() if station in coords]
    if not available:
        raise SystemExit('No station in the dataset matches the collected coordinates.')

    profiles, references = {}, {}
    for state, (lat, lon) in STATE_CENTROIDS.items():
        nearest = min(available, key=lambda station: distance_km(lat, lon, *coords[station]))
        gap = distance_km(lat, lon, *coords[nearest])
        if gap > args.max_distance_km:
            # A far-away gauge is not representative; the caller keeps its formula value.
            references[state] = {'station': nearest, 'distance_km': round(gap, 0),
                                 'skipped': True, 'reason': 'no station within range'}
            continue
        rows = frame[frame['Station'] == nearest]
        quantiles = rows[FEATURE_COLUMNS].quantile(args.quantile)
        # Keys match the API contract (underscored); values are clamped to the same
        # limits the endpoint validates, so a profile is always accepted as input.
        profiles[state] = {
            column.replace(' ', '_'): round(clamp(float(quantiles[column]), *FEATURE_BOUNDS[column]), 2)
            for column in FEATURE_COLUMNS
        }
        references[state] = {
            'station': nearest,
            'distance_km': round(gap, 0),
            'station_days': int(len(rows)),
            'flood_day_rate': round(float(rows['Target'].mean()), 4),
            'quantile': args.quantile,
        }

    payload = {
        'generated_from': 'data/dated/flood_dated.csv',
        'station_days': int(len(frame)),
        'stations': len(available),
        'default_quantile': args.quantile,
        'profiles': profiles,  # uncovered states are absent, the app keeps its estimate
        'references': references,
    }
    with open(OUT, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2)
    covered = sum(1 for ref in references.values() if not ref.get('skipped'))
    print(f'wrote {OUT}: {covered} of {len(STATE_CENTROIDS)} states covered by a gauge '
          f'within {args.max_distance_km:.0f} km, from {len(available)} stations '
          f'({payload["station_days"]} station-days, quantile {args.quantile})')
    for state in ('Assam', 'Kerala', 'Rajasthan', 'Uttar Pradesh', 'Odisha'):
        ref = references[state]
        if ref.get('skipped'):
            print(f'  {state:<16} skipped (nearest gauge {ref["station"]} is {ref["distance_km"]:.0f} km away)')
            continue
        prof = profiles[state]
        print(f'  {state:<16} via {ref["station"]:<12} seasonal={prof["Seasonal_Rainfall"]:>7} '
              f'river={prof["River_Water_Level"]:>5} soil={prof["Soil_Moisture"]:>5}')


if __name__ == '__main__':
    main()
