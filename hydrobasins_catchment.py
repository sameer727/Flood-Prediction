"""Resolve each gauge's upstream watershed from HydroBASINS NEXT_DOWN topology.

Why this replaces 5-point radial sampling: a radial cross around a gauge mixes in rain
that falls *downstream* or across a ridge in another watershed, while missing the monsoon
that fell 200 km upstream in the same basin - which is what actually produces the flood
wave at the gauge.

Method
------
1. Locate the HydroBASINS polygon containing the gauge. A coastal or border gauge may sit
   a few metres outside its polygon, so a snap up to ``MAX_SNAP_KM`` is allowed and the
   distance is recorded. Beyond that the gauge fails loudly instead of silently picking an
   unrelated basin.
2. Walk ``NEXT_DOWN`` backwards (children -> parent) to collect every upstream polygon.
3. Split the upstream polygons into two hydrological bands by geodesic distance from the
   gauge: ``near`` (0-150 km, 1-3 day peaks) and ``far`` (150-400 km, 3-7 day flood waves
   on the Ganga/Brahmaputra scale). Uniformly averaging a 1,200 km basin dilutes the
   signal, so bands are weighted separately.
4. Pick the top-K polygons per band by ``SUB_AREA`` and weight them by area (weights sum
   to 1.0 inside each band), then persist everything to a committed JSON so nightly runs
   never parse the 21 MB shapefile again.

Usage:
    python fetch_hydrobasins.py                 # once, downloads the layer
    python hydrobasins_catchment.py             # builds data/hydrobasins/station_upstream_basins.json
    python hydrobasins_catchment.py --stations Tezpur Patna --out /tmp/preview.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.abspath(__file__))
SHAPEFILE = os.path.join(ROOT, 'data', 'hydrobasins', 'hybas_as_lev07_v1c.shp')
STATION_STATES = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')
OUT = os.path.join(ROOT, 'data', 'hydrobasins', 'station_upstream_basins.json')

MAX_SNAP_KM = 15.0
NEAR_KM = 150.0
FAR_KM = 400.0
TOP_K = 5
#: HydroBASINS level 07 draws river main stems as separate sliver polygons (Patna sits in
#: a 111 km2 sliver with no upstream children). When the containing polygon's upstream
#: area is implausibly small the anchor moves ONE step downstream along NEXT_DOWN, which
#: is the polygon that actually drains that reach. Coastal basins are never escalated:
#: their small area is real, not an artefact.
MIN_ANCHOR_AREA_KM2 = 5000.0
EARTH_RADIUS_KM = 6371.0


def distance_km(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    dphi = math.radians(lat_b - lat_a)
    dlam = math.radians(lon_b - lon_a)
    half_phi = math.sin(dphi / 2.0)
    half_lambda = math.sin(dlam / 2.0)
    h = half_phi * half_phi + math.cos(phi_a) * math.cos(phi_b) * half_lambda * half_lambda
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(max(0.0, h)))


# --------------------------------------------------------------------------- geometry


def _ring_contains(ring: Sequence[Sequence[float]], x: float, y: float) -> bool:
    inside = False
    count = len(ring)
    j = count - 1
    for i in range(count):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-18) + xi):
            inside = not inside
        j = i
    return inside


def contains(parts: Sequence[Sequence[Sequence[float]]], x: float, y: float) -> bool:
    """Point-in-polygon across all rings: first ring is the shell, the rest are holes."""
    if not parts:
        return False
    if not _ring_contains(parts[0], x, y):
        return False
    return not any(_ring_contains(hole, x, y) for hole in parts[1:])


def _point_segment_km(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    """Distance from a point to one segment, in km (local equirectangular projection)."""
    scale_x = math.cos(math.radians(py)) * 111.32
    scale_y = 110.57
    px_m, py_m = px * scale_x, py * scale_y
    ax_m, ay_m = ax * scale_x, ay * scale_y
    bx_m, by_m = bx * scale_x, by * scale_y
    dx, dy = bx_m - ax_m, by_m - ay_m
    if dx == 0 and dy == 0:
        return math.hypot(px_m - ax_m, py_m - ay_m)
    t = ((px_m - ax_m) * dx + (py_m - ay_m) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px_m - (ax_m + t * dx), py_m - (ay_m + t * dy))


def boundary_distance_km(parts: Sequence[Sequence[Sequence[float]]], lat: float, lon: float) -> float:
    """Shortest distance from a point to any polygon boundary segment."""
    best = float('inf')
    for ring in parts:
        for index in range(len(ring) - 1):
            gap = _point_segment_km(lon, lat, ring[index][0], ring[index][1],
                                    ring[index + 1][0], ring[index + 1][1])
            if gap < best:
                best = gap
    return best


def centroid(parts: Sequence[Sequence[Sequence[float]]]) -> Tuple[float, float]:
    """Area-free centroid: mean of the exterior ring, good enough for distance banding."""
    ring = parts[0] if parts else []
    if not ring:
        return 0.0, 0.0
    lon = sum(point[0] for point in ring) / len(ring)
    lat = sum(point[1] for point in ring) / len(ring)
    return lat, lon


def bbox_of(parts: Sequence[Sequence[Sequence[float]]]) -> Tuple[float, float, float, float]:
    xs = [point[0] for ring in parts for point in ring]
    ys = [point[1] for ring in parts for point in ring]
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


# ---------------------------------------------------------------------- topology/graph


def build_topology(records: Iterable[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """HYBAS_ID -> {next_down, sub_area, parts, bbox}; skips polygons without an id."""
    topology: Dict[int, Dict[str, Any]] = {}
    for record in records:
        hybas = record.get('HYBAS_ID')
        if hybas is None:
            continue
        parts = record.get('parts') or []
        topology[int(hybas)] = {
            'hybas_id': int(hybas),
            'next_down': int(record['NEXT_DOWN']) if record.get('NEXT_DOWN') is not None else None,
            'sub_area': float(record.get('SUB_AREA') or 0.0),
            'parts': parts,
            'bbox': bbox_of(parts),
        }
    return topology


def children_map(topology: Dict[int, Dict[str, Any]]) -> Dict[int, List[int]]:
    """NEXT_DOWN -> [upstream polygons that drain into it]."""
    children: Dict[int, List[int]] = {}
    for hybas, entry in topology.items():
        parent = entry.get('next_down')
        if parent is not None:
            children.setdefault(parent, []).append(hybas)
    return children


def upstream_ids(topology: Dict[int, Dict[str, Any]], hybas_id: int) -> List[int]:
    """The gauge polygon plus everything that drains into it (never downstream)."""
    if hybas_id not in topology:
        return []
    children = children_map(topology)
    collected: List[int] = []
    stack = [hybas_id]
    seen = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        collected.append(current)
        stack.extend(children.get(current, []))
    return collected


def locate_topology(topology: Dict[int, Dict[str, Any]], lat: float, lon: float,
                    max_snap_km: float = MAX_SNAP_KM):
    """Return (hybas_id, snap_km). Containment first, then a bounded snap to the boundary."""
    for hybas, entry in topology.items():
        _xmin, _ymin, xmax, ymax = entry['bbox']
        if contains(entry['parts'], lon, lat):
            return hybas, 0.0
    best_id, best_gap = None, float('inf')
    for hybas, entry in topology.items():
        xmin, ymin, xmax, ymax = entry['bbox']
        # cheap bbox reject before the expensive segment scan
        if not (xmin - 0.5 <= lon <= xmax + 0.5 and ymin - 0.5 <= lat <= ymax + 0.5):
            continue
        gap = boundary_distance_km(entry['parts'], lat, lon)
        if gap < best_gap:
            best_id, best_gap = hybas, gap
    if best_id is not None and best_gap <= max_snap_km:
        return best_id, round(best_gap, 3)
    if best_id is None:
        raise ValueError(
            f'no HydroBASINS polygon near {lat},{lon} within {max_snap_km} km - '
            'refusing to guess a basin')
    raise ValueError(
        f'nearest polygon {best_id} is {best_gap:.1f} km from {lat},{lon} '
        f'(limit {max_snap_km} km) - refusing to guess a basin')


def upstream_area_km2(topology: Dict[int, Dict[str, Any]], hybas_id: int) -> float:
    """Summed SUB_AREA of the gauge polygon and everything draining into it."""
    return sum(topology[hybas]['sub_area'] for hybas in upstream_ids(topology, hybas_id))


def resolve_anchor(topology: Dict[int, Dict[str, Any]], lat: float, lon: float,
                   max_snap_km: float = MAX_SNAP_KM,
                   min_area_km2: float = MIN_ANCHOR_AREA_KM2):
    """Gauge -> (hybas_id, snap_km, escalation). Escalates sliver polygons one step down."""
    hybas, snap = locate_topology(topology, lat, lon, max_snap_km)
    area = upstream_area_km2(topology, hybas)
    escalated = None
    if area < min_area_km2:
        downstream = topology[hybas].get('next_down')
        if downstream in topology:
            downstream_area = upstream_area_km2(topology, downstream)
            if downstream_area > area:
                escalated = {'from_hybas_id': hybas, 'from_area_km2': round(area, 1),
                             'reason': 'sliver polygon with no upstream children; anchored one '
                                       'step downstream along NEXT_DOWN'}
                hybas, area = downstream, downstream_area
    return hybas, snap, escalated


def banded_points(topology: Dict[int, Dict[str, Any]], lat: float, lon: float, hybas_id: int,
                  near_km: float = NEAR_KM, far_km: float = FAR_KM, top_k: int = TOP_K) -> Dict[str, Any]:
    """Area-weighted sampling points per distance band for one gauge.

    Weights are normalised inside each band, so a band with no polygons yields an empty
    list and zero weight (headwater / coastal gauge) rather than dividing by zero.
    """
    ids = upstream_ids(topology, hybas_id)
    near: List[Dict[str, Any]] = []
    far: List[Dict[str, Any]] = []
    beyond = 0
    total_area = 0.0
    for hybas in ids:
        entry = topology[hybas]
        area = float(entry['sub_area'])
        total_area += area
        point_lat, point_lon = centroid(entry['parts'])
        gap = distance_km(lat, lon, point_lat, point_lon)
        row = {'hybas_id': hybas, 'lat': round(point_lat, 5), 'lon': round(point_lon, 5),
               'area_km2': round(area, 1), 'distance_km': round(gap, 1)}
        if gap <= near_km:
            near.append(row)
        elif gap <= far_km:
            far.append(row)
        else:
            beyond += 1  # kept for diagnostics only; a 1,200 km cell would dilute the signal

    def _select(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        chosen = sorted(rows, key=lambda item: item['area_km2'], reverse=True)[:top_k]
        total = sum(item['area_km2'] for item in chosen)
        if total <= 0:
            return []
        for item in chosen:
            item['weight'] = round(item['area_km2'] / total, 6)
        # guard against rounding drift so the weights always sum to 1.0
        drift = round(1.0 - sum(item['weight'] for item in chosen), 6)
        if chosen and drift:
            chosen[0]['weight'] = round(chosen[0]['weight'] + drift, 6)
        return chosen

    near_points, far_points = _select(near), _select(far)
    return {
        'hybas_id': hybas_id,
        'total_up_area_km2': round(total_area, 1),
        'subbasin_count': len(ids),
        'near_area_km2': round(sum(item['area_km2'] for item in near), 1),
        'far_area_km2': round(sum(item['area_km2'] for item in far), 1),
        'beyond_band_km': beyond,
        'near_points': near_points,
        'far_points': far_points,
        'headwater': not far_points,
    }


# ---------------------------------------------------------------------------------- run


def read_shapefile(path: str = SHAPEFILE,
                   fields: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """Read HydroBASINS attributes and polygon parts with pyshp (no GDAL).

    ``fields`` narrows what is kept; the default is the set the catchment features need. Pass
    extra names (e.g. ``MAIN_BAS``) when the caller needs basin grouping - see
    ``gauge_association.py``.
    """
    import shapefile  # pyshp

    if not os.path.exists(path):
        raise SystemExit(f'{path} not found - run: python fetch_hydrobasins.py')
    reader = shapefile.Reader(path)
    available = [field[0] for field in reader.fields[1:]]
    wanted = tuple(fields) if fields else (
        'HYBAS_ID', 'NEXT_DOWN', 'SUB_AREA', 'NEXT_SINK', 'PFAF_ID')
    missing = [name for name in wanted if name not in available]
    if missing:
        raise SystemExit(f'{path} has no field(s) {missing}; available: {available}')
    records: List[Dict[str, Any]] = []
    for shape_record in reader.iterShapeRecords():
        attributes = dict(zip(available, shape_record.record))
        row: Dict[str, Any] = {key: attributes.get(key) for key in wanted}
        parts: List[Sequence[Sequence[float]]] = []
        points = shape_record.shape.points
        starts = list(shape_record.shape.parts) + [len(points)]
        for index in range(len(starts) - 1):
            parts.append(points[starts[index]:starts[index + 1]])
        row['parts'] = parts
        records.append(row)
    reader.close()
    return records


def build_station_mapping(stations: Sequence[Dict[str, Any]], topology: Dict[int, Dict[str, Any]],
                          max_snap_km: float = MAX_SNAP_KM, near_km: float = NEAR_KM,
                          far_km: float = FAR_KM, top_k: int = TOP_K) -> Dict[str, Any]:
    """Per-station upstream basins. Raises on a gauge no polygon can represent."""
    resolved, failures = {}, []
    for station in stations:
        name, lat, lon = station['station'], float(station['lat']), float(station['lon'])
        try:
            hybas, snap, escalated = resolve_anchor(topology, lat, lon, max_snap_km)
        except ValueError as error:
            failures.append({'station': name, 'lat': lat, 'lon': lon, 'reason': str(error)})
            continue
        mapping = banded_points(topology, lat, lon, hybas, near_km, far_km, top_k)
        mapping.update({'station': name, 'lat': lat, 'lon': lon, 'snap_km': snap,
                        'state': station.get('state'), 'anchor_escalated': escalated,
                        # full upstream set, so dam linkage never needs the raw shapefile
                        'upstream_hybas_ids': sorted(upstream_ids(topology, hybas))})
        resolved[name] = mapping
    return {'stations': resolved, 'failures': failures}


def load_stations(path: str = STATION_STATES) -> List[Dict[str, Any]]:
    import pandas as pd

    frame = pd.read_csv(path)
    frame = frame[frame['in_india'].astype(str).str.lower() == 'yes']
    return frame.to_dict('records')


def summarise(mapping: Dict[str, Any]) -> Dict[str, Any]:
    stations = mapping['stations']
    areas = sorted((item.get('total_up_area_km2') or 0.0 for item in stations.values()), reverse=True)
    snapped = {name: item['snap_km'] for name, item in stations.items() if item.get('snap_km')}
    headwaters = sorted(name for name, item in stations.items() if item.get('headwater'))
    escalated = sorted(name for name, item in stations.items() if item.get('anchor_escalated'))
    return {
        'stations_resolved': len(stations),
        'stations_failed': len(mapping['failures']),
        'failures': mapping['failures'],
        'snapped': snapped,
        'resolved_via_snap': len(snapped),
        'headwater_stations': headwaters,
        'anchor_escalated': escalated,
        'upstream_area_km2': {
            'min': round(areas[-1], 1) if areas else None,
            'median': round(areas[len(areas) // 2], 1) if areas else None,
            'max': round(areas[0], 1) if areas else None,
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--shapefile', default=SHAPEFILE)
    parser.add_argument('--stations', nargs='*', default=None,
                        help='Only these station names (default: every Indian gauge).')
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--max-snap-km', type=float, default=MAX_SNAP_KM)
    parser.add_argument('--near-km', type=float, default=NEAR_KM)
    parser.add_argument('--far-km', type=float, default=FAR_KM)
    parser.add_argument('--top-k', type=int, default=TOP_K)
    args = parser.parse_args(argv)

    stations = load_stations()
    if args.stations:
        wanted = {name.lower() for name in args.stations}
        stations = [row for row in stations if str(row['station']).lower() in wanted]
        if not stations:
            raise SystemExit('none of the requested stations are known')
    print(f'reading {os.path.basename(args.shapefile)} ...')
    topology = build_topology(read_shapefile(args.shapefile))
    print(f'  {len(topology):,} HydroBASINS polygons loaded')

    mapping = build_station_mapping(stations, topology, args.max_snap_km,
                                    args.near_km, args.far_km, args.top_k)
    summary = summarise(mapping)
    payload = {
        'generated_from': os.path.basename(args.shapefile),
        'params': {'max_snap_km': args.max_snap_km, 'near_km': args.near_km,
                   'far_km': args.far_km, 'top_k': args.top_k},
        'summary': summary,
        'stations': mapping['stations'],
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload, handle, indent=2)

    print(f'wrote {args.out}')
    print(f"  resolved {summary['stations_resolved']} stations, "
          f"{summary['stations_failed']} failed, {summary['resolved_via_snap']} snapped")
    areas = summary['upstream_area_km2']
    print(f"  upstream area km2: min {areas['min']:,} | median {areas['median']:,} | "
          f"max {areas['max']:,}")
    if summary['headwater_stations']:
        print(f"  headwater (no far band): {', '.join(summary['headwater_stations'])}")
    if summary['anchor_escalated']:
        print(f"  anchor escalated (sliver polygons): {', '.join(summary['anchor_escalated'])}")
    if summary['snapped']:
        print('  snapped: ' + ', '.join(f'{name} {km:.1f} km' for name, km in summary['snapped'].items()))
    for failure in summary['failures']:
        print(f"  FAILED {failure['station']}: {failure['reason']}")
    return 0 if not summary['failures'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
