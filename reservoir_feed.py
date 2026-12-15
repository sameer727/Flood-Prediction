"""Reservoir level feed: read dam/reservoir levels from a local snapshot.

Reservoir releases are the strongest short-term driver on regulated rivers, and
the model cannot see them today. There is no free, stable, documented API for
India-WRIS reservoir levels, so this module reads a snapshot file that a scheduled
job (or a person) fills in, and keeps the app honest about whether it is present.

Contract - data/reservoir/reservoir_levels.csv:

    date,reservoir,latitude,longitude,level_pct,storage_bcm
    2026-12-14,Tezpur Dam,26.62,92.79,88.4,1.20

level_pct is percent of full reservoir level (0-100). Only the most recent row
per reservoir is used. Nothing is guessed: with no file the endpoint says so.
"""
import csv
import math
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATH = os.path.join(ROOT, 'data', 'reservoir', 'reservoir_levels.csv')


def snapshot_path():
    return os.environ.get('RESERVOIR_PATH') or DEFAULT_PATH


def distance_km(lat_a, lon_a, lat_b, lon_b):
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    dphi = math.radians(lat_b - lat_a)
    dlam = math.radians(lon_b - lon_a)
    half_phi = math.sin(dphi / 2.0)
    half_lambda = math.sin(dlam / 2.0)
    h = half_phi * half_phi + math.cos(phi_a) * math.cos(phi_b) * half_lambda * half_lambda
    return 2.0 * 6371.0 * math.asin(math.sqrt(h))


def band_for_level(level_pct):
    """Band a reservoir against full capacity.

    Thresholds are a documented heuristic, not measured: above 85% of full level a
    regulated river is usually spilling or about to, above 60% there is little
    remaining buffer for the next rain event.
    """
    try:
        level = float(level_pct)
    except (TypeError, ValueError):
        return 'normal', 'level unknown'
    if level >= 85.0:
        return 'warn', f"at {level:.0f}% of full level - little buffer left"
    if level >= 60.0:
        return 'watch', f"at {level:.0f}% of full level"
    return 'normal', f"at {level:.0f}% of full level"


def load_levels(path=None):
    """Latest row per reservoir. Returns {} when the snapshot is absent."""
    path = path or snapshot_path()
    if not os.path.exists(path):
        return {}
    latest = {}
    with open(path, 'r', encoding='utf-8', newline='') as handle:
        for row in csv.DictReader(handle):
            try:
                name = row['reservoir'].strip()
                latitude = float(row['latitude'])
                longitude = float(row['longitude'])
            except (KeyError, TypeError, ValueError):
                continue
            if not name:
                continue
            day = (row.get('date') or '').strip()
            if name in latest and day < latest[name]['date']:
                continue
            latest[name] = {
                'name': name, 'date': day, 'latitude': latitude, 'longitude': longitude,
                'level_pct': _as_float(row.get('level_pct')),
                'storage_bcm': _as_float(row.get('storage_bcm')),
            }
    return latest


def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def nearest_reservoir(lat, lon, max_distance_km=200.0, levels=None):
    """Closest reservoir to a point, or (None, None) if none is close enough."""
    levels = levels if levels is not None else load_levels()
    best, best_gap = None, None
    for entry in levels.values():
        gap = distance_km(lat, lon, entry['latitude'], entry['longitude'])
        if best_gap is None or gap < best_gap:
            best, best_gap = entry, gap
    if best is None or best_gap > max_distance_km:
        return None, None
    return best, round(best_gap, 0)


def status_for(lat, lon):
    """JSON-ready reservoir context for the nearest reservoir."""
    levels = load_levels()
    if not levels:
        return {'available': False,
                'reason': 'no reservoir snapshot yet',
                'ingest_hint': 'write data/reservoir/reservoir_levels.csv '
                               '(date,reservoir,latitude,longitude,level_pct,storage_bcm)'}
    entry, gap = nearest_reservoir(lat, lon, levels=levels)
    if entry is None:
        return {'available': False, 'reason': 'no reservoir within 200 km'}
    band, reason = band_for_level(entry['level_pct'])
    return {
        'available': True, 'reservoir': entry['name'], 'date': entry['date'],
        'distance_km': gap, 'level_pct': entry['level_pct'],
        'storage_bcm': entry['storage_bcm'], 'band': band, 'reason': reason,
        'source': 'local reservoir snapshot (fill from India-WRIS or the dam operator)',
    }
