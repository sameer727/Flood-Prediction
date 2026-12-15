"""Link reservoirs to gauges through the HydroBASINS watershed, not by radius.

Radius matching links a dam to any gauge near it - including dams that sit *downstream* of
the gauge (whose releases therefore cannot cause its flood) and dams in a neighbouring
watershed. This module uses the NEXT_DOWN DAG built in Task #4 instead:

    a reservoir links to a gauge if and only if
        reservoir.HYBAS_ID  is in  gauge.upstream_hybas_ids
    and the two are within MAX_LINK_KM geodesic distance.

The upstream id sets come from the committed mapping artifact, so linkage never needs the
21 MB shapefile. The reservoir's own HYBAS_ID is resolved once with the shapefile and
cached in the artifact (``reservoir_hybas_ids``), so later runs are reproducible in CI.

Output: data/hydrobasins/reservoir_gauge_links.json (committed).

Usage:
    python reservoir_basin_link.py                 # build/reuse cached reservoir basins
    python reservoir_basin_link.py --relocate      # re-resolve reservoir basins from the shapefile
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

import hydrobasins_catchment as hb

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIONS = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')
REGISTRY = os.path.join(ROOT, 'data', 'reservoir', 'reservoir_registry.csv')
OUT = os.path.join(ROOT, 'data', 'hydrobasins', 'reservoir_gauge_links.json')
SHAPEFILE = os.path.join(ROOT, 'data', 'hydrobasins', 'hybas_as_lev07_v1c.shp')
MAX_LINK_KM = 400.0


def load_registry(path: str = REGISTRY) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        raise SystemExit(f'{path} not found - the reservoir registry is required')
    with open(path, 'r', encoding='utf-8', newline='') as handle:
        rows = list(csv.DictReader(handle))
    reservoirs = []
    for row in rows:
        name = (row.get('reservoir_name') or '').strip()
        if not name:
            continue
        reservoirs.append({
            'reservoir_id': hb_name_slug(name),
            'reservoir_name': name,
            'state': (row.get('state') or '').strip() or None,
            'river_basin': (row.get('river_basin') or '').strip() or None,
            'lat': float(row['lat']), 'lon': float(row['lon']),
            'live_capacity_bcm': float(row['live_capacity_bcm'])
            if row.get('live_capacity_bcm') else None,
        })
    return reservoirs


def hb_name_slug(name: str) -> str:
    import re
    import unicodedata
    text = unicodedata.normalize('NFKD', str(name)).lower()
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]+', '-', text).strip('-')


def load_station_mapping(path: str = STATIONS) -> Dict[str, Dict[str, Any]]:
    if not os.path.exists(path):
        raise SystemExit(f'{path} not found - run: python hydrobasins_catchment.py')
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    stations = payload.get('stations') or {}
    missing = [name for name, entry in stations.items() if 'upstream_hybas_ids' not in entry]
    if missing:
        raise SystemExit(
            f'{path} predates upstream id persistence for {len(missing)} stations - '
            're-run: python hydrobasins_catchment.py')
    return stations


def resolve_reservoir_basins(reservoirs: Sequence[Dict[str, Any]],
                             shapefile: str = SHAPEFILE) -> Dict[str, Dict[str, Any]]:
    """reservoir_id -> {hybas_id, snap_km} using the bounded snap from Task #4."""
    if not os.path.exists(shapefile):
        raise SystemExit(f'{shapefile} not found - run: python fetch_hydrobasins.py')
    topology = hb.build_topology(hb.read_shapefile(shapefile))
    resolved: Dict[str, Dict[str, Any]] = {}
    for reservoir in reservoirs:
        hybas, snap, escalated = hb.resolve_anchor(topology, reservoir['lat'], reservoir['lon'])
        resolved[reservoir['reservoir_id']] = {
            'hybas_id': hybas, 'snap_km': snap,
            'anchor_escalated': bool(escalated)}
    return resolved


def link(reservoirs: Sequence[Dict[str, Any]], reservoir_basins: Dict[str, Dict[str, Any]],
         stations: Dict[str, Dict[str, Any]], max_km: float = MAX_LINK_KM) -> Dict[str, Any]:
    """Build the reservoir -> gauge links and the diagnostics explaining every exclusion."""
    links: Dict[str, List[Dict[str, Any]]] = {}
    linked_reservoirs: Dict[str, List[str]] = {}
    unmapped: List[Dict[str, Any]] = []

    for reservoir in reservoirs:
        basin = reservoir_basins.get(reservoir['reservoir_id'])
        if not basin or basin.get('hybas_id') is None:
            unmapped.append({**reservoir, 'reason': 'no HydroBASINS polygon within 15 km'})
            continue
        hit_any = False
        for station, entry in stations.items():
            upstream = set(entry.get('upstream_hybas_ids') or [])
            if basin['hybas_id'] not in upstream:
                continue
            distance = hb.distance_km(reservoir['lat'], reservoir['lon'],
                                      float(entry['lat']), float(entry['lon']))
            if distance > max_km:
                unmapped.append({**reservoir, 'station': station,
                                 'reason': f'upstream of {station} but {distance:.0f} km away '
                                           f'(> {max_km:.0f} km)'})
                hit_any = True
                continue
            hit_any = True
            links.setdefault(station, []).append({
                'reservoir_id': reservoir['reservoir_id'],
                'reservoir_name': reservoir['reservoir_name'],
                'distance_km': round(distance, 1),
                'hybas_id': basin['hybas_id'],
                'live_capacity_bcm': reservoir.get('live_capacity_bcm'),
                'state': reservoir.get('state'),
                'river_basin': reservoir.get('river_basin'),
            })
            linked_reservoirs.setdefault(reservoir['reservoir_id'], []).append(station)
        if not hit_any:
            unmapped.append({**reservoir,
                             'reason': 'its basin is not upstream of any monitored gauge'})

    for station, rows in links.items():
        rows.sort(key=lambda item: item['distance_km'])
    gauges = {}
    for station, entry in stations.items():
        rows = links.get(station, [])
        gauges[station] = {
            'state': entry.get('state'),
            'hybas_id': entry.get('hybas_id'),
            'lat': entry.get('lat'), 'lon': entry.get('lon'),
            'upstream_reservoirs': rows,
            'reservoir_count': len(rows),
            'total_upstream_capacity_bcm': round(sum(
                row['live_capacity_bcm'] or 0.0 for row in rows), 3),
        }

    diagnostics = {
        'reservoirs_total': len(reservoirs),
        'reservoirs_mapped_to_basin': sum(1 for item in reservoirs
                                          if reservoir_basins.get(item['reservoir_id'], {}).get('hybas_id')),
        'reservoirs_linked': len([item for item in reservoirs
                                  if item['reservoir_id'] in linked_reservoirs]),
        'gauges_total': len(stations),
        'gauges_with_reservoir': sum(1 for row in gauges.values() if row['reservoir_count']),
        'max_link_km': max_km,
        'unmapped': unmapped,
    }
    return {'gauges': gauges, 'diagnostics': diagnostics,
            'reservoir_basins': reservoir_basins}


def build(registry_path: str = REGISTRY, stations_path: str = STATIONS,
          out_path: str = OUT, relocate: bool = False,
          shapefile: str = SHAPEFILE) -> Dict[str, Any]:
    reservoirs = load_registry(registry_path)
    stations = load_station_mapping(stations_path)

    previous: Dict[str, Any] = {}
    if os.path.exists(out_path) and not relocate:
        with open(out_path, encoding='utf-8') as handle:
            previous = json.load(handle)
    reservoir_basins = previous.get('reservoir_basins') or {}
    if relocate or not reservoir_basins:
        reservoir_basins = resolve_reservoir_basins(reservoirs, shapefile)

    result = link(reservoirs, reservoir_basins, stations)
    payload = {
        'generated_from': [os.path.relpath(registry_path, ROOT),
                           os.path.relpath(stations_path, ROOT)],
        'rule': 'reservoir HYBAS_ID must be in the gauge upstream set and within '
                f'{MAX_LINK_KM:.0f} km; downstream and adjacent-watershed dams are excluded',
        **result,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload, handle, indent=2)
    return payload


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--registry', default=REGISTRY)
    parser.add_argument('--stations', default=STATIONS)
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--relocate', action='store_true',
                        help='Re-resolve reservoir basins from the shapefile.')
    args = parser.parse_args(argv)

    payload = build(args.registry, args.stations, args.out, args.relocate)
    diagnostics = payload['diagnostics']
    print(f"wrote {args.out}")
    print(f"  reservoirs: {diagnostics['reservoirs_total']} | mapped to a basin "
          f"{diagnostics['reservoirs_mapped_to_basin']} | linked to a gauge "
          f"{diagnostics['reservoirs_linked']}")
    print(f"  gauges with >=1 upstream reservoir: {diagnostics['gauges_with_reservoir']} "
          f"of {diagnostics['gauges_total']}")
    top = sorted(payload['gauges'].items(),
                 key=lambda item: -item[1]['total_upstream_capacity_bcm'])[:6]
    for station, entry in top:
        if not entry['reservoir_count']:
            continue
        names = ', '.join(row['reservoir_name'] for row in entry['upstream_reservoirs'])
        print(f"    {station:<14} {entry['reservoir_count']} dam(s), "
              f"{entry['total_upstream_capacity_bcm']:.2f} BCM: {names}")
    for item in diagnostics['unmapped']:
        print(f"    EXCLUDED {item['reservoir_name']}: {item['reason']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
