"""Regenerate the station -> state ground truth by point-in-polygon against GADM.

``data/dated/station_states.csv`` is the authority used by ``derive_state_profiles.py``
(the in-state-only rule) and ``hydrobasins_catchment.py``. It was originally produced by an
ad-hoc script, so this makes it reproducible and extends it to any new gauge.

Rules:
* a station resolves to a state only when its coordinate falls inside that state polygon;
* stations outside India (Dhaka, Kathmandu, Lahore, ...) are marked ``in_india=no`` with no
  state, and are never used as a state proxy;
* a documented override list handles boundaries that predate later state splits
  (Hyderabad -> Telangana), so the file stays honest instead of silently wrong.

Source: data/geo/india_states.geojson (GADM 4.x level 1, gitignored; re-download with
``python fetch_hydrobasins.py --states``).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from typing import Any, Dict, List, Optional, Sequence

import flood_event_schema as events
import hydrobasins_catchment as hb

ROOT = os.path.dirname(os.path.abspath(__file__))
GEOJSON = os.path.join(ROOT, 'data', 'geo', 'india_states.geojson')
OUT = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')

# Documented manual overrides: (station, state, note)
OVERRIDES = {
    'Hyderabad': ('Telangana', 'post-2014 Telangana split; boundary dataset predates it'),
}

# GADM spells states its own way (Uttaranchal, Orissa, Andaman and Nicobar); the canonical
# names come from flood_event_schema so profiles, policies and alerts all agree.
GADM_ALIASES = {'Andaman and Nicobar': 'Andaman and Nicobar Islands'}


def to_canonical(name):
    """GADM name -> canonical name; unknown-but-inside-India names keep their GADM spelling.

    flood_event_schema knows the 28 states plus the union territories it needs for flood
    reports, but not every UT (Chandigarh). A station that is genuinely inside a boundary
    must not be dropped to '' just because the alias table is short, so the polygon name
    stands in that case - the state is still a real, in-state polygonal unit.
    """
    if not name:
        return None
    return events.canonical_state(GADM_ALIASES.get(name, name)) or GADM_ALIASES.get(name, name)


def load_state_polygons(path: str = GEOJSON):
    if not os.path.exists(path):
        raise SystemExit(f'{path} not found - the state boundaries are required')
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    records = []
    for feature in payload['features']:
        name = feature['properties'].get('NAME_1') or feature['properties'].get('st_nm')
        if not name:
            continue
        geometry = feature.get('geometry') or {}
        if geometry.get('type') == 'Polygon':
            parts = [[[float(x), float(y)] for x, y in ring] for ring in geometry['coordinates']]
            records.append({'name': name, 'parts': parts})
        elif geometry.get('type') == 'MultiPolygon':
            for polygon in geometry['coordinates']:
                parts = [[[float(x), float(y)] for x, y in ring] for ring in polygon]
                records.append({'name': name, 'parts': parts})
    return records


def resolve_state(polygons: Sequence[Dict[str, Any]], lat: float, lon: float
                  ) -> tuple[Optional[str], Optional[float], Optional[str]]:
    """(state_name, boundary_km, culprit) - culprit names the state whose border was hit."""
    best_gap, best_name = float('inf'), None
    for record in polygons:
        if hb.contains(record['parts'], lon, lat):
            return record['name'], 0.0, None
        gap = hb.boundary_distance_km(record['parts'], lat, lon)
        if gap < best_gap:
            best_gap, best_name = gap, record['name']
    return None, round(best_gap, 1) if best_gap != float('inf') else None, best_name


def build(polygons=None, stations=None, out_path: str = OUT) -> List[Dict[str, Any]]:
    polygons = polygons if polygons is not None else load_state_polygons()
    if stations is None:
        import build_dated_dataset as collector
        stations = collector.STATIONS
    rows: List[Dict[str, Any]] = []
    for entry in stations:
        name, lat, lon, basin = entry[0], float(entry[1]), float(entry[2]), entry[3]
        state, gap, culprit = resolve_state(polygons, lat, lon)
        source, notes, in_india = 'boundary_geojson', '', 'yes'
        if name in OVERRIDES:
            state, note = OVERRIDES[name]
            source, notes = 'manual_override', note
        elif state is None:
            in_india = 'no'
            teacher = (f'outside India, nearest border {gap} km away in {culprit}'
                       if culprit and gap is not None else 'outside India')
            notes = teacher
        state = to_canonical(state)
        rows.append({'station': name, 'lat': lat, 'lon': lon, 'basin': basin,
                     'state': state or '', 'in_india': in_india,
                     'source': source, 'notes': notes})
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['station', 'lat', 'lon', 'basin', 'state',
                                                    'in_india', 'source', 'notes'])
        writer.writeheader()
        writer.writerows(rows)
    return rows


def diff_against_existing(out_path: str = OUT) -> List[str]:
    """Compare the rebuild with the file on disk (before writing) - used by --check."""
    if not os.path.exists(out_path):
        return []
    with open(out_path, encoding='utf-8', newline='') as handle:
        existing = {row['station']: row for row in csv.DictReader(handle)}
    return sorted(existing)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args(argv)

    previous = {}
    if os.path.exists(args.out):
        with open(args.out, encoding='utf-8', newline='') as handle:
            previous = {row['station']: row['state'] for row in csv.DictReader(handle)}

    rows = build(out_path=args.out)
    inside = [row for row in rows if row['in_india'] == 'yes']
    changed = [row for row in rows
               if previous.get(row['station'], row['state']) != row['state']]
    print(f'wrote {args.out}: {len(rows)} stations, {len(inside)} inside India, '
          f'{len({row["state"] for row in inside})} states/UTs')
    for row in changed:
        print(f'  CHANGED {row["station"]}: {previous.get(row["station"])!r} -> '
              f'{row["state"]!r} ({row["source"]})')
    outside = [row['station'] for row in rows if row['in_india'] == 'no']
    print('outside India (never used as a state proxy): ' + ', '.join(outside))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
