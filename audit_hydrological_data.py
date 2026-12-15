"""Hydrological data audit (P3.1): what is actually on disk, and what is missing.

Writes ``hydrological_data_audit.json``. It inspects real files - record counts, DBF fields,
CRS from the .prj, file sizes - so the report cannot drift from the repository.

    python audit_hydrological_data.py
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import time
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, 'hydrological_data_audit.json')
HYBAS = os.path.join(ROOT, 'data', 'hydrobasins', 'hybas_as_lev07_v1c.shp')
STATION_BASINS = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')
STATION_STATES = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')
RESERVOIR_LINKS = os.path.join(ROOT, 'data', 'hydrobasins', 'reservoir_gauge_links.json')
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')


def _prj_crs(path: str) -> Optional[str]:
    prj = path.replace('.shp', '.prj')
    if not os.path.exists(prj):
        return None
    with open(prj, encoding='utf-8', errors='replace') as handle:
        return handle.read().strip()[:400]


def _shapefile_facts(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {'present': False}
    import shapefile  # pyshp

    reader = shapefile.Reader(path)
    fields = [field[0] for field in reader.fields[1:]]
    count = len(reader)
    shape_type = reader.shapeTypeName
    bbox = list(reader.bbox)
    crs = _prj_crs(path)
    reader.close()
    # no .prj ships with this layer, so the CRS is established from the coordinate range,
    # never asserted from the product name
    degrees = (crs is None and -180 <= bbox[0] <= 180 and -180 <= bbox[2] <= 180
               and -90 <= bbox[1] <= 90 and -90 <= bbox[3] <= 90)
    return {
        'present': True,
        'path': os.path.relpath(path, ROOT).replace(os.sep, '/'),
        'bytes': os.path.getsize(path),
        'records': count,
        'geometry_type': shape_type,
        'fields': fields,
        'bbox': [round(value, 4) for value in bbox],
        'crs_declared': crs is not None,
        'crs_note': ('no .prj in the download: coordinate range used instead of an assumed CRS'
                     if crs is None else 'declared by the shapefile .prj'),
        'crs_is_geographic_wgs84': bool(crs and 'GCS_WGS_1984' in crs),
        'coordinates_are_decimal_degrees': bool(degrees),
    }


def _gauge_facts() -> Dict[str, Any]:
    rows: List[Dict[str, str]] = []
    if os.path.exists(STATION_STATES):
        with open(STATION_STATES, encoding='utf-8', newline='') as handle:
            rows = list(csv.DictReader(handle))
    in_india = [row for row in rows if (row.get('in_india') or '').lower() == 'yes']
    basins = {}
    if os.path.exists(STATION_BASINS):
        with open(STATION_BASINS, encoding='utf-8') as handle:
            basins = (json.load(handle) or {}).get('stations') or {}
    production = []
    if os.path.exists(PROFILES):
        with open(PROFILES, encoding='utf-8') as handle:
            production = list(((json.load(handle) or {}).get('references') or {}).values())
    active_gauges = {entry.get('station') for entry in production}
    snapped = [name for name, row in basins.items() if row.get('hybas_id') is not None]
    snap_values = [row.get('snap_km') for row in basins.values()
                   if isinstance(row.get('snap_km'), (int, float))]
    return {
        'station_rows': len(rows),
        'station_rows_in_india': len(in_india),
        'gauges_with_basin_snap': len(snapped),
        'gauges_unresolved': [row['station'] for row in in_india
                              if row['station'] not in basins],
        'max_snap_km': max(snap_values) if snap_values else None,
        'mean_snap_km': round(sum(snap_values) / len(snap_values), 2) if snap_values else None,
        'gauges_used_by_production_profiles': len([g for g in active_gauges if g]),
        'states_with_profiles': len(production),
        'reservoir_link_gauges': len(((json.load(open(RESERVOIR_LINKS, encoding='utf-8'))
                                       .get('gauges') or {})
                                      if os.path.exists(RESERVOIR_LINKS) else {})),
    }


def build() -> Dict[str, Any]:
    hydro = _shapefile_facts(HYBAS)
    rivers = {
        'present': bool(glob.glob(os.path.join(ROOT, 'data', 'hydrobasins', '*riv*'))
                        or glob.glob(os.path.join(ROOT, 'data', '**', '*hyriv*'),
                                     recursive=True)),
        'reason': ('HydroRIVERS is not installed. Reach-level snapping, confluence detection '
                   'and network distance in kilometres are therefore unavailable and are '
                   'reported as null rather than estimated.'),
        'acquisition': {
            'product': 'HydroRIVERS (Asia)',
            'url': 'https://www.hydrosheds.org/products/hydrorivers',
            'script': 'not implemented - add a fetcher, keep the vectors gitignored',
            'licence': 'HydroSHEDS: free for scientific/non-commercial use with attribution; '
                       'vector redistribution restricted',
        },
        'fields_expected': ['HYRIV_ID', 'NEXT_DOWN', 'MAIN_RIV', 'HYBAS_L12', 'LENGTH_KM',
                            'UP_CELLS', 'DIS_AV_CMS'],
    }
    audit = {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'hydrobasins_level07': hydro,
        'hydrorivers': rivers,
        'usable_for': ([
            'sub-basin membership (HYBAS_ID)',
            'drainage direction and flow paths (NEXT_DOWN)',
            'watershed grouping (MAIN_BAS)',
            'upstream catchment area (UP_AREA)',
        ] if hydro.get('present') else ['nothing: the level-07 layer is absent']),
        'not_usable_for': [
            'river reach identity or name',
            'distance along the network in kilometres',
            'confluence-level routing',
            'flow direction from geometry alone (never inferred from coordinates)',
        ],
        'gauges': _gauge_facts(),
        'licensing': {
            'hydrobasins': 'HydroSHEDS terms: scientific/non-commercial use with attribution; '
                           'vector redistribution restricted. Files are gitignored; only derived '
                           'per-gauge mappings are kept.',
            'gadm': 'Redistribution and commercial use not allowed without prior permission; '
                    'atlas artifacts are gitignored.',
            'report_redistribution': 'associations, tiers and distances are derived facts and '
                                     'are written without geometry - see DATA_LICENSES.md.',
        },
    }
    return audit


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args(argv)
    payload = build()
    with open(args.out, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload, handle, indent=2)
    hydro = payload['hydrobasins_level07']
    print(f'wrote {args.out}')
    print(f"  HydroBASINS level-07: {hydro.get('records')} polygons, "
          f"{len(hydro.get('fields') or [])} fields, "
          f"decimal degrees={hydro.get('coordinates_are_decimal_degrees')}, "
          f"crs declared={hydro.get('crs_declared')}")
    print(f"  HydroRIVERS present: {payload['hydrorivers']['present']}")
    gauges = payload['gauges']
    print(f"  gauges: {gauges['station_rows']} rows, {gauges['station_rows_in_india']} in India, "
          f"{gauges['gauges_with_basin_snap']} snapped, max snap {gauges['max_snap_km']} km")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
