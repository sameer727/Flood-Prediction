"""Build the committed State -> District -> Block administrative atlas.

Source
------
GADM 4.1 level 2 (districts) and level 3 (sub-districts / tehsils / blocks) for India, both
downloaded by ``python fetch_admin_boundaries.py`` into ``data/geo/`` (gitignored). GADM is
used because it is openly licensed, has stable IDs and covers the whole country uniformly.

Honesty rules this script enforces
----------------------------------
* every district is normalised to one of the 30 canonical states in ``state_profiles.json``;
  GADM's six non-modelled union territories are excluded **and listed with a reason** in the
  report, never silently dropped;
* a district's gauge is always inside the same state (``station_states.csv``), and every
  record carries a spatial-precision tier, so a village is never implied to have its own
  river gauge;
* GADM has no village layer for India, so ``villages`` is empty unless a real village file is
  supplied with ``--villages``. Nothing is invented to fill the level.

Usage:
    python build_district_atlas.py                 # build + verify
    python build_district_atlas.py --villages data/geo/india_villages.csv
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import re
import time
import zipfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import flood_event_schema as events
import gauge_association as gaa
import hydrobasins_catchment as hb

ROOT = os.path.dirname(os.path.abspath(__file__))
GADM2 = os.path.join(ROOT, 'data', 'geo', 'gadm41_IND_2.json.zip')
GADM3 = os.path.join(ROOT, 'data', 'geo', 'gadm41_IND_3.json.zip')
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')
STATION_STATES = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')
RESERVOIR_LINKS = os.path.join(ROOT, 'data', 'hydrobasins', 'reservoir_gauge_links.json')
CANONICAL_EVENTS = os.path.join(ROOT, 'data', 'processed', 'flood_events_canonical.csv')
SHAPEFILE = os.path.join(ROOT, 'data', 'hydrobasins', 'hybas_as_lev07_v1c.shp')
GADM_SHP = os.path.join(ROOT, 'data', 'geo', 'gadm41_IND_shp.zip')
OUT_DIR = os.path.join(ROOT, 'data', 'atlas')
OUT = os.path.join(OUT_DIR, 'india_admin_hierarchy.json.gz')
REPORT = os.path.join(OUT_DIR, 'district_atlas_report.json')

# GADM spells states without spaces and with its own conventions. Only spellings that map
# onto one of the 30 modelled states are listed here; the union territories the model does
# not cover (Andaman and Nicobar, Lakshadweep, Puducherry, Chandigarh, DNH and Daman and Diu)
# are simply excluded below and reported with that reason.
GADM_STATE_ALIASES = {
    'nctofdelhi': 'Delhi',
    'jammuandkashmir': 'Jammu & Kashmir',
}

#: Distance tiers, in kilometres, used to label how local the evidence really is.
TIER_LOCAL_KM = 50.0
TIER_REGIONAL_KM = 150.0


def tier_for(distance_km: float) -> str:
    if distance_km <= TIER_LOCAL_KM:
        return 'local_gauge'
    if distance_km <= TIER_REGIONAL_KM:
        return 'regional_basin_proxy'
    return 'distant_state_proxy'


def normalise_state(name: str) -> Optional[str]:
    """GADM state label -> one of the 30 canonical states, or None when not modelled."""
    if not name:
        return None
    squeezed = re.sub(r'[^a-z]', '', name.lower())
    if squeezed in GADM_STATE_ALIASES:
        return GADM_STATE_ALIASES[squeezed]
    canonical = events.canonical_state(name)
    if canonical in CANONICAL_STATES:
        return canonical
    # GADM drops the spaces: 'UttarPradesh' -> 'Uttar Pradesh'
    for candidate in CANONICAL_STATES:
        if re.sub(r'[^a-z]', '', candidate.lower()) == squeezed:
            return candidate
    return None


def load_canonical_states(path: str = PROFILES) -> List[str]:
    with open(path, encoding='utf-8') as handle:
        profiles = json.load(handle)
    return sorted(profiles['references'])


CANONICAL_STATES: List[str] = load_canonical_states()


def load_gadm(level: int) -> List[Dict[str, Any]]:
    path = GADM2 if level == 2 else GADM3
    if not os.path.exists(path):
        raise SystemExit(f'{path} not found - run: python fetch_admin_boundaries.py')
    with zipfile.ZipFile(path) as archive:
        name = [item for item in archive.namelist() if item.endswith('.json')][0]
        payload = json.loads(archive.read(name))
    records = []
    for feature in payload['features']:
        properties = feature['properties']
        geometry = feature.get('geometry') or {}
        parts: List[List[List[float]]] = []
        if geometry.get('type') == 'Polygon':
            parts = [[[float(x), float(y)] for x, y in ring] for ring in geometry['coordinates']]
        elif geometry.get('type') == 'MultiPolygon':
            biggest = max(geometry['coordinates'], key=lambda poly: len(poly[0]))
            parts = [[[float(x), float(y)] for x, y in ring] for ring in biggest]
        records.append({'properties': properties, 'parts': parts})
    return records


def gadm_name_overrides(zip_path: str = GADM_SHP) -> Dict[str, Dict[str, str]]:
    """GID -> pretty name from the GADM DBF.

    The GADM JSON export strips spaces from names ("EastSikkim", "North24Parganas") while the
    shapefile attribute table keeps them ("East Sikkim", "North 24 Parganas"). The geometry is
    easier to read from JSON, so the names are taken from the DBF and joined on GID.
    """
    overrides: Dict[str, Dict[str, str]] = {'NAME_2': {}, 'NAME_3': {}}
    if not os.path.exists(zip_path):
        return overrides
    import tempfile

    import shapefile  # pyshp
    directory = tempfile.mkdtemp()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.namelist():
            if member.startswith('gadm41_IND_2.') or member.startswith('gadm41_IND_3.'):
                archive.extract(member, directory)
    for level, field, target in ((2, 'NAME_2', 'NAME_2'), (3, 'NAME_3', 'NAME_3')):
        base = os.path.join(directory, f'gadm41_IND_{level}')
        if not os.path.exists(base + '.shp'):
            continue
        for record in shapefile.Reader(base, encoding='utf-8').records():
            values = record.as_dict()
            gid = values.get(f'GID_{level}')
            name = (values.get(field) or '').strip()
            if gid and name:
                overrides[target][gid] = name
    return overrides


def centroid_of(parts: Sequence[Sequence[Sequence[float]]]) -> Optional[Tuple[float, float]]:
    lat, lon = hb.centroid(parts) if parts else (None, None)
    if lat is None or lon is None:
        return None
    return float(lat), float(lon)


def load_station_states(path: str = STATION_STATES) -> Dict[str, Dict[str, Any]]:
    with open(path, encoding='utf-8', newline='') as handle:
        return {row['station']: row for row in csv.DictReader(handle)}


GAUGE_BASINS = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')
HYDRO_FIELDS = ('HYBAS_ID', 'NEXT_DOWN', 'SUB_AREA', 'MAIN_BAS')


def load_gauge_objects(stations: Dict[str, Dict[str, Any]]) -> List[Any]:
    """In-India gauges with their HydroBASINS polygon, so association can use the flow graph.

    A gauge missing from `station_upstream_basins.json` keeps `hybas_id=None`: it can still be
    chosen by distance, but never as a flow-path match, because nothing proves its basin.
    """
    basins: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(GAUGE_BASINS):
        with open(GAUGE_BASINS, encoding='utf-8') as handle:
            basins = (json.load(handle) or {}).get('stations') or {}
    gauges = []
    for station, row in sorted(stations.items()):
        if row.get('in_india') != 'yes' or not row.get('state'):
            continue
        try:
            lat, lon = float(row['lat']), float(row['lon'])
        except (TypeError, ValueError):
            continue
        basin = basins.get(station) or {}
        gauges.append(gaa.Gauge(station=station, lat=lat, lon=lon, state=row['state'],
                                hybas_id=basin.get('hybas_id'), snap_km=basin.get('snap_km')))
    return gauges


def gauges_by_state(stations: Dict[str, Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for name, row in stations.items():
        state = row.get('state')
        if not state or row.get('in_india') != 'yes':
            continue
        try:
            lat, lon = float(row['lat']), float(row['lon'])
        except (TypeError, ValueError):
            continue
        grouped.setdefault(state, []).append({'station': name, 'lat': lat, 'lon': lon})
    return grouped


def nearest_in_state(state: str, lat: float, lon: float,
                     grouped: Dict[str, List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    best = None
    for gauge in grouped.get(state) or []:
        gap = hb.distance_km(lat, lon, gauge['lat'], gauge['lon'])
        if best is None or gap < best['distance_km']:
            best = {'station': gauge['station'], 'lat': gauge['lat'], 'lon': gauge['lon'],
                    'distance_km': round(gap, 1)}
    return best


def load_upstream_dams(path: str = RESERVOIR_LINKS) -> Dict[str, List[Dict[str, Any]]]:
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    dams = {}
    for gauge, entry in (payload.get('gauges') or {}).items():
        dams[gauge] = entry.get('upstream_reservoirs') or []
    return dams


def load_canonical_floods(path: str = CANONICAL_EVENTS) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding='utf-8', newline='') as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        row['district_tokens'] = {token.strip().lower()
                                  for token in re.split(r'[;,/|]', row.get('districts') or '')
                                  if token.strip()}
        # The curated corpus records no district column, but every event carries an
        # approximate centroid in its notes; that is the only honest spatial handle.
        match = re.search(r'centroid\s*=\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)',
                          row.get('notes') or '')
        row['centroid'] = (float(match.group(1)), float(match.group(2))) if match else None
    return rows


CENTROID_MATCH_KM = 100.0


def floods_for_district(state: str, district: str, district_lat: Optional[float],
                        district_lon: Optional[float],
                        floods: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Canonical events attributable to this district, with the evidence stated.

    Two ways an event is attributed, and the record always says which one was used:

    * ``district`` - the source names this district (populated in future ingests);
    * ``centroid_approx`` - the source only gives a centroid; it is attributed when it falls
      within ``CENTROID_MATCH_KM`` of the district centroid, and the distance is recorded.

    Anything else stays a state-level event and is reported as such instead of being spread
    across every district in the state.
    """
    needle = re.sub(r'[^a-z]', '', district.lower())
    matches: List[Dict[str, Any]] = []
    for row in floods:
        if (row.get('state') or '') != state:
            continue
        tokens = {re.sub(r'[^a-z]', '', token) for token in row['district_tokens']}
        if needle and needle in tokens:
            matches.append({**row, 'match_level': 'district', 'approx_distance_km': None})
            continue
        centroid = row.get('centroid')
        if centroid and district_lat is not None and district_lon is not None:
            gap = hb.distance_km(district_lat, district_lon, centroid[0], centroid[1])
            if gap <= CENTROID_MATCH_KM:
                matches.append({**row, 'match_level': 'centroid_approx',
                                'approx_distance_km': round(gap, 1)})
    matches.sort(key=lambda row: row.get('start_date') or '', reverse=True)
    return {
        'count': len(matches),
        'match_level': (matches[0]['match_level'] if matches else 'none'),
        'latest': (matches[0].get('start_date') if matches else None),
        'latest_source': (matches[0].get('source') if matches else None),
        'latest_event_id': (matches[0].get('event_id') if matches else None),
        'note': ('attributed by recorded district name' if matches and
                 matches[0]['match_level'] == 'district' else
                 (f'approximate: event centroid within {CENTROID_MATCH_KM:.0f} km of the '
                  'district centroid' if matches else None)),
        'events': [{'event_id': row.get('event_id'), 'start_date': row.get('start_date'),
                    'end_date': row.get('end_date'), 'source': row.get('source'),
                    'river_basin': row.get('river_basin'),
                    'severity': row.get('severity'),
                    'match_level': row['match_level'],
                    'approx_distance_km': row.get('approx_distance_km')}
                   for row in matches[:5]],
    }


def load_villages(path: Optional[str]) -> Dict[Tuple[str, str, str], List[Dict[str, Any]]]:
    """Optional village layer: state,district,block,name[,lat,lon] CSV."""
    if not path or not os.path.exists(path):
        return {}
    grouped: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    with open(path, encoding='utf-8', newline='') as handle:
        for row in csv.DictReader(handle):
            key = ((row.get('state') or '').strip(), (row.get('district') or '').strip(),
                   (row.get('block') or '').strip())
            entry = {'name': (row.get('village') or row.get('name') or '').strip()}
            try:
                entry['lat'] = float(row['lat'])
                entry['lon'] = float(row['lon'])
            except (KeyError, TypeError, ValueError):
                entry['lat'] = entry['lon'] = None
            grouped.setdefault(key, []).append(entry)
    return grouped


def hybas_for(topology, lat: Optional[float], lon: Optional[float]) -> Optional[int]:
    if topology is None or lat is None or lon is None:
        return None
    try:
        anchor, _snap, _escalated = hb.resolve_anchor(topology, lat, lon)
        return int(anchor) if anchor is not None else None
    except Exception:
        return None


def build(gadm2_path: str = GADM2, gadm3_path: str = GADM3, villages_path: Optional[str] = None,
          output: str = OUT, report_path: str = REPORT) -> Dict[str, Any]:
    started = time.time()
    stations = load_station_states()
    grouped = gauges_by_state(stations)
    gauges = load_gauge_objects(stations)
    dams_by_gauge = load_upstream_dams()
    floods = load_canonical_floods()
    villages = load_villages(villages_path)

    overrides = gadm_name_overrides()
    topology = None
    graph = None
    if os.path.exists(SHAPEFILE):
        hydro = hb.read_shapefile(SHAPEFILE, fields=HYDRO_FIELDS)
        topology = hb.build_topology(hydro)
        graph = gaa.BasinGraph(hydro)

    excluded: List[Dict[str, str]] = []
    states: Dict[str, Dict[str, Any]] = {
        state: {'name': state, 'districts': []} for state in CANONICAL_STATES}

    for record in load_gadm(2):
        properties = record['properties']
        gadm_state = properties.get('NAME_1') or ''
        state = normalise_state(gadm_state)
        district = (overrides['NAME_2'].get(properties.get('GID_2'))
                    or properties.get('NAME_2') or '').strip()
        if state is None:
            excluded.append({'gadm_state': gadm_state, 'district': district,
                             'reason': 'not one of the 30 modelled states'})
            continue
        if not district:
            excluded.append({'gadm_state': gadm_state, 'district': '',
                             'reason': 'district name missing in source'})
            continue
        lat, lon = centroid_of(record['parts'])
        hybas_id = hybas_for(topology, lat, lon)
        association = gaa.select_gauge(gauges, graph, state, lat, lon, hybas_id)
        gauge = {'station': association.station,
                 'distance_km': association.distance_km} if association.station else None
        district_entry = {
            'name': district,
            'gadm_id': properties.get('GID_2'),
            'lat': round(lat, 4) if lat is not None else None,
            'lon': round(lon, 4) if lon is not None else None,
            # `nearest_gauge` is kept for API compatibility and now holds the *associated*
            # gauge; `nearest_euclidean_gauge` preserves the old distance-only answer.
            'nearest_gauge': gauge['station'] if gauge else None,
            'gauge_distance_km': association.distance_km,
            'resolution': tier_for(association.distance_km) if gauge else 'no_in_state_gauge',
            'state_reference_gauge': None,
            'hybas_id': hybas_id,
            'upstream_dams': [],
            'blocks': [],
            'historical_floods': floods_for_district(state, district, lat, lon, floods),
            **association.as_dict(),
        }
        if gauge:
            district_entry['upstream_dams'] = [
                {'name': dam.get('reservoir_name'), 'reservoir_id': dam.get('reservoir_id'),
                 'capacity_bcm': dam.get('live_capacity_bcm')}
                for dam in dams_by_gauge.get(gauge['station'], [])]
        states[state]['districts'].append(district_entry)

    # sub-districts / blocks, grouped by (state, district)
    index: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for state_entry in states.values():
        for district_entry in state_entry['districts']:
            index[(state_entry['name'], re.sub(r'[^a-z0-9]', '',
                                               district_entry['name'].lower()))] = district_entry

    for record in load_gadm(3):
        properties = record['properties']
        state = normalise_state(properties.get('NAME_1') or '')
        if state is None:
            continue
        district_name = (overrides['NAME_2'].get(properties.get('GID_2'))
                         or properties.get('NAME_2') or '').strip()
        block_name = (overrides['NAME_3'].get(properties.get('GID_3'))
                      or properties.get('NAME_3') or '').strip()
        if not district_name or not block_name or block_name.lower().startswith('n.a'):
            continue
        parent = index.get((state, re.sub(r'[^a-z0-9]', '', district_name.lower())))
        if parent is None:
            continue
        lat, lon = centroid_of(record['parts'])
        block_hybas = hybas_for(topology, lat, lon)
        association = gaa.select_gauge(gauges, graph, state, lat, lon, block_hybas)
        gauge = {'distance_km': association.distance_km} if association.station else None
        parent['blocks'].append({
            'name': block_name,
            'gadm_id': properties.get('GID_3'),
            'lat': round(lat, 4) if lat is not None else None,
            'lon': round(lon, 4) if lon is not None else None,
            'nearest_gauge': association.station,
            'gauge_distance_km': association.distance_km,
            'resolution': tier_for(association.distance_km) if gauge else 'no_in_state_gauge',
            'hybas_id': block_hybas,
            'villages': [],
            **association.as_dict(),
        })

    for state_entry in states.values():
        for district_entry in state_entry['districts']:
            reference = (_STATE_REFERENCES or {}).get(state_entry['name']) or {}
            district_entry['state_reference_gauge'] = reference.get('station')
            district_entry['blocks'].sort(key=lambda block: block['name'])
            for block in district_entry['blocks']:
                key = (state_entry['name'], district_entry['name'], block['name'])
                villagers = villages.get(key) or []
                block['villages'] = [{'name': item['name'], 'lat': item['lat'], 'lon': item['lon'],
                                      'nearest_gauge': block['nearest_gauge'],
                                      'gauge_distance_km': block['gauge_distance_km'],
                                      'resolution': block['resolution']}
                                     for item in villagers]

    tiers = {'local_gauge': 0, 'regional_basin_proxy': 0, 'distant_state_proxy': 0,
             'no_in_state_gauge': 0}
    for state_entry in states.values():
        state_entry['districts'].sort(key=lambda district: district['name'])
        for district_entry in state_entry['districts']:
            tiers[district_entry['resolution']] += 1
        if not state_entry['districts']:
            excluded.append({'gadm_state': state_entry['name'], 'district': '',
                             'reason': 'no district polygons in the source'})

    state_events: Dict[str, Dict[str, Any]] = {}
    for row in floods:
        state_name = row.get('state') or ''
        entry = state_events.setdefault(state_name, {'count': 0, 'latest': None,
                                                     'latest_source': None})
        entry['count'] += 1
        start = row.get('start_date') or ''
        if not entry['latest'] or start > entry['latest']:
            entry['latest'] = start
            entry['latest_source'] = row.get('source')
    for state_entry in states.values():
        state_entry['historical_events'] = state_events.get(
            state_entry['name'], {'count': 0, 'latest': None, 'latest_source': None})

    payload = {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'source': 'GADM 4.1 level 2 (districts) and level 3 (blocks) for India',
        'source_license': 'GADM: free for academic and non-commercial use, attribution required',
        'village_layer': ('supplied via --villages' if villages else
                          'not bundled: GADM has no village level for India; add an LGD/DataMeet '
                          'village CSV with --villages to populate it'),
        'tiers': {'local_km': TIER_LOCAL_KM, 'regional_km': TIER_REGIONAL_KM},
        'states': [states[state] for state in CANONICAL_STATES],
    }

    os.makedirs(os.path.dirname(output), exist_ok=True)
    with gzip.open(output, 'wt', encoding='utf-8') as handle:
        json.dump(payload, handle, separators=(',', ':'))

    report = {
        'generated_at': payload['generated_at'],
        'build_seconds': round(time.time() - started, 1),
        'source': payload['source'],
        'states': len(payload['states']),
        'districts': sum(len(state['districts']) for state in payload['states']),
        'blocks': sum(len(district['blocks']) for state in payload['states']
                      for district in state['districts']),
        'villages': sum(len(block['villages']) for state in payload['states']
                        for district in state['districts'] for block in district['blocks']),
        'resolution_tiers': tiers,
        'districts_with_historical_floods': sum(
            1 for state in payload['states'] for district in state['districts']
            if district['historical_floods']['count']),
        'districts_with_upstream_dams': sum(
            1 for state in payload['states'] for district in state['districts']
            if district['upstream_dams']),
        'districts_with_hybas': sum(1 for state in payload['states']
                                    for district in state['districts']
                                    if district['hybas_id']),
        'excluded': excluded,
        'artifact_bytes': os.path.getsize(output),
        'village_layer': payload['village_layer'],
    }
    with open(report_path, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(report, handle, indent=2)
    return report


_STATE_REFERENCES: Dict[str, Any] = {}


def load_state_references(path: str = PROFILES) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as handle:
        return (json.load(handle) or {}).get('references') or {}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--villages', default=None,
                        help='Optional state,district,block,village[,lat,lon] CSV.')
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--report', default=REPORT)
    args = parser.parse_args(argv)

    global _STATE_REFERENCES
    _STATE_REFERENCES = load_state_references()
    report = build(villages_path=args.villages, output=args.out, report_path=args.report)
    print(f"wrote {args.out} ({report['artifact_bytes'] / 1e6:.2f} MB compressed)")
    print(f"  states {report['states']} | districts {report['districts']} | "
          f"blocks {report['blocks']} | villages {report['villages']}")
    print(f"  tiers {report['resolution_tiers']}")
    print(f"  districts with HYBAS_ID {report['districts_with_hybas']} | "
          f"with upstream dams {report['districts_with_upstream_dams']} | "
          f"with canonical floods {report['districts_with_historical_floods']}")
    print(f"  excluded units: {len(report['excluded'])}")
    for item in report['excluded'][:6]:
        print(f"    {item['gadm_state']}: {item['reason']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
