"""Basin- and flow-path-aware gauge association (Phase 3).

Replaces "nearest gauge in the same state" with an ordered, auditable hierarchy built on the
HydroBASINS Level 07 directed drainage graph (`HYBAS_ID` -> `NEXT_DOWN`, grouped by
`MAIN_BAS`).

What this can and cannot claim
------------------------------
The evidence is **basin membership and drainage direction**, not river-reach geometry.
HydroRIVERS is not installed (see `hydrological_data_audit.json`), so:

* a district and a gauge in the same Level 07 polygon really do share one drainage unit;
* a gauge downstream/upstream along `NEXT_DOWN` really does sit on the same flow path;
* but no network distance in kilometres is computed, and `network_distance_km` is reported as
  `None` rather than invented from degrees.

These are association categories, never confidence percentages: they are not validated
forecasts for the district.

Tier order (strict, never skipped)
----------------------------------
1. ``same_subbasin``                 gauge polygon == district polygon
2. ``same_flow_path_downstream``     district drains into the gauge's polygon (<= 250 km)
3. ``same_flow_path_upstream``       gauge's polygon drains into the district's (<= 200 km)
4. ``same_main_basin``               shares ``MAIN_BAS``, different flow path
5. ``cross_basin_state_fallback``    in-state gauge in another watershed (explicitly flagged)
6. ``unmapped_basin_fallback``       the district has no HydroBASINS polygon at all
7. ``no_in_state_gauge``             nothing available (never given a fake low risk)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

EARTH_RADIUS_KM = 6371.0088

DOWNSTREAM_MAX_KM = 250.0
UPSTREAM_MAX_KM = 200.0
MAX_FLOW_HOPS = 80          # safety bound on DAG walks; recorded on every result

TIER_ORDER: Tuple[str, ...] = (
    'same_subbasin',
    'same_flow_path_downstream',
    'same_flow_path_upstream',
    'same_main_basin',
    'cross_basin_state_fallback',
    'unmapped_basin_fallback',
    'no_in_state_gauge',
)

CONFIDENCE: Dict[str, str] = {
    'same_subbasin': 'high',
    'same_flow_path_downstream': 'medium',
    'same_flow_path_upstream': 'medium',
    'same_main_basin': 'low',
    'cross_basin_state_fallback': 'low',
    'unmapped_basin_fallback': 'low',
    'no_in_state_gauge': 'none',
}

TIER_REASONS: Dict[str, str] = {
    'same_subbasin': 'gauge sits in the same HydroBASINS level-07 polygon as the location',
    'same_flow_path_downstream':
        'the location drains into the gauge polygon along NEXT_DOWN, so the gauge measures '
        'runoff leaving this area',
    'same_flow_path_upstream':
        'the gauge sits upstream along NEXT_DOWN: a flood wave there propagates into this '
        'area, which is not the same evidence as a downstream gauge',
    'same_main_basin': 'no direct flow path, but the same MAIN_BAS watershed',
    'cross_basin_state_fallback':
        'no in-state gauge shares a watershed; nearest in-state gauge used and flagged',
    'unmapped_basin_fallback':
        'no HydroBASINS polygon for this location, so association cannot be hydrological',
    'no_in_state_gauge': 'no gauge inside the state - no association is claimed',
}


def distance_km(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    """Great-circle distance; never computed from raw degrees."""
    phi_a, phi_b = math.radians(lat_a), math.radians(lat_b)
    d_phi = phi_b - phi_a
    d_lambda = math.radians(lon_b - lon_a)
    a = (math.sin(d_phi / 2) ** 2
         + math.cos(phi_a) * math.cos(phi_b) * math.sin(d_lambda / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


# --------------------------------------------------------------------------- the graph


class BasinGraph:
    """Directed drainage graph over HydroBASINS level-07 polygons.

    ``rows`` are dicts with ``HYBAS_ID``, ``NEXT_DOWN`` and (optionally) ``MAIN_BAS``.
    ``NEXT_DOWN == 0`` means the polygon drains to the ocean/outlet; such an edge is never
    followed, which keeps the walk inside the published network.
    """

    def __init__(self, rows: Iterable[Dict[str, Any]]):
        self.main_bas: Dict[int, Optional[int]] = {}
        self.next_down: Dict[int, Optional[int]] = {}
        self._children: Dict[int, List[int]] = {}
        self._paths: Dict[Tuple[int, str], List[Tuple[int, int]]] = {}
        for row in rows:
            hybas = row.get('HYBAS_ID') or row.get('hybas_id')
            if hybas is None:
                continue
            hybas = int(hybas)
            self.main_bas[hybas] = _as_int(row.get('MAIN_BAS') or row.get('main_bas'))
            downstream = _as_int(row.get('NEXT_DOWN', row.get('next_down')))
            self.next_down[hybas] = downstream if downstream not in (0, None) else None
            if self.next_down[hybas] is not None:
                self._children.setdefault(self.next_down[hybas], []).append(hybas)
        for children in self._children.values():
            children.sort()

    def __len__(self) -> int:
        return len(self.next_down)

    def basin_of(self, hybas_id: Optional[int]) -> Optional[int]:
        if hybas_id is None:
            return None
        own = self.main_bas.get(int(hybas_id))
        return own if own is not None else None

    def downstream_ids(self, hybas_id: int, max_hops: int = MAX_FLOW_HOPS
                       ) -> List[Tuple[int, int]]:
        """[(polygon, hops)] strictly downstream, nearest first; cycle-safe."""
        return self._walk(int(hybas_id), 'down', max_hops)

    def upstream_ids(self, hybas_id: int, max_hops: int = MAX_FLOW_HOPS) -> List[Tuple[int, int]]:
        """[(polygon, hops)] strictly upstream, nearest first; cycle-safe."""
        return self._walk(int(hybas_id), 'up', max_hops)

    def _walk(self, start: int, direction: str, max_hops: int) -> List[Tuple[int, int]]:
        key = (start, direction)
        cached = self._paths.get(key)
        if cached is not None:
            return cached
        seen = {start}
        frontier = [start]
        collected: List[Tuple[int, int]] = []
        hops = 0
        while frontier and hops < max_hops:
            hops += 1
            nxt: List[int] = []
            for node in frontier:
                neighbours = ([self.next_down.get(node)] if direction == 'down'
                              else self._children.get(node, []))
                for neighbour in neighbours:
                    if neighbour is None or neighbour in seen:
                        continue
                    seen.add(neighbour)
                    collected.append((neighbour, hops))
                    nxt.append(neighbour)
            frontier = nxt
        self._paths[key] = collected
        return collected


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------- gauges


@dataclass(frozen=True)
class Gauge:
    station: str
    lat: float
    lon: float
    state: Optional[str] = None
    hybas_id: Optional[int] = None
    snap_km: Optional[float] = None


def gauges_from_mapping(mapping: Dict[str, Dict[str, Any]],
                        states: Optional[Dict[str, str]] = None) -> List[Gauge]:
    """Build gauges from `station_upstream_basins.json`-style records."""
    gauges: List[Gauge] = []
    for station, row in sorted(mapping.items()):
        lat, lon = row.get('lat'), row.get('lon')
        if lat is None or lon is None:
            continue
        gauges.append(Gauge(
            station=station,
            lat=float(lat),
            lon=float(lon),
            state=(states or {}).get(station) or row.get('state'),
            hybas_id=_as_int(row.get('hybas_id')),
            snap_km=row.get('snap_km')))
    return gauges


# ------------------------------------------------------------------------ association


@dataclass
class Association:
    """One association result with the evidence that produced it."""

    station: Optional[str]
    tier: str
    confidence: str
    distance_km: Optional[float]
    same_main_basin: bool
    cross_basin_fallback: bool
    flow_hops: Optional[int] = None
    nearest_euclidean_station: Optional[str] = None
    nearest_euclidean_km: Optional[float] = None
    reassigned_from_euclidean: bool = False
    network_distance_km: Optional[float] = None
    reason: str = ''
    limitations: List[str] = field(default_factory=list)
    alternatives: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            'associated_gauge': self.station,
            'association_tier': self.tier,
            'association_confidence': self.confidence,
            'association_reason': self.reason,
            'flow_hops': self.flow_hops,
            'same_main_basin': self.same_main_basin,
            'cross_basin_fallback': self.cross_basin_fallback,
            'gauge_distance_km': round(self.distance_km, 2) if self.distance_km is not None
            else None,
            'nearest_euclidean_gauge': self.nearest_euclidean_station,
            'nearest_euclidean_km': round(self.nearest_euclidean_km, 2)
            if self.nearest_euclidean_km is not None else None,
            'reassigned_from_euclidean': self.reassigned_from_euclidean,
            'network_distance_km': self.network_distance_km,
            'limitations': list(self.limitations),
            'alternatives': self.alternatives,
        }


def _nearest(gauge_list: Sequence[Gauge], lat: float, lon: float) -> Tuple[Optional[Gauge], float]:
    """Closest gauge, alphabetical station as a deterministic tie-break."""
    best, best_km = None, math.inf
    for gauge in sorted(gauge_list, key=lambda g: g.station):
        gap = distance_km(lat, lon, gauge.lat, gauge.lon)
        if gap < best_km - 1e-9:
            best, best_km = gauge, gap
    return best, best_km


def select_gauge(gauges: Sequence[Gauge], graph: Optional[BasinGraph], state: Optional[str],
                 lat: Optional[float], lon: Optional[float],
                 hybas_id: Optional[int],
                 downstream_max_km: float = DOWNSTREAM_MAX_KM,
                 upstream_max_km: float = UPSTREAM_MAX_KM,
                 max_hops: int = MAX_FLOW_HOPS) -> Association:
    """Pick the best-evidenced **in-state** gauge for one location.

    Never returns a gauge from another state, and never invents one: an empty state list means
    ``no_in_state_gauge`` with ``station=None``.
    """
    in_state = [g for g in gauges if state is None or g.state == state]
    nearest_any, nearest_any_km = _nearest(in_state, lat, lon) if in_state and lat is not None \
        else (None, math.inf)
    nearest_km = None if nearest_any is None else nearest_any_km

    def finish(station: Optional[Gauge], tier: str, km: Optional[float],
               hops: Optional[int] = None, alternatives: Optional[List[Dict[str, Any]]] = None
               ) -> Association:
        same_basin = False
        if station is not None and hybas_id is not None and graph is not None:
            same_basin = (graph.basin_of(station.hybas_id) is not None
                          and graph.basin_of(station.hybas_id) == graph.basin_of(hybas_id))
        reassigned = (station is not None and nearest_any is not None
                      and station.station != nearest_any.station)
        limitations: List[str] = []
        if tier in ('same_main_basin', 'cross_basin_state_fallback'):
            limitations.append('not on a shared flow path: association is basin- or '
                               'distance-based only')
        if tier == 'unmapped_basin_fallback':
            limitations.append('this location has no HydroBASINS level-07 polygon')
        if tier == 'same_flow_path_upstream':
            limitations.append('upstream gauge: a flood wave there reaches this area later, so '
                               'the gauge is not a local observation of it')
        if tier != 'no_in_state_gauge':
            limitations.append('association describes hydrological context, not a validated '
                               'district-level flood forecast')
        return Association(
            station=station.station if station else None,
            tier=tier,
            confidence=CONFIDENCE[tier],
            distance_km=km,
            same_main_basin=same_basin,
            cross_basin_fallback=tier == 'cross_basin_state_fallback',
            flow_hops=hops,
            nearest_euclidean_station=nearest_any.station if nearest_any else None,
            nearest_euclidean_km=nearest_km,
            reassigned_from_euclidean=reassigned,
            network_distance_km=None,
            reason=TIER_REASONS[tier],
            limitations=limitations,
            alternatives=alternatives or [])

    if not in_state or lat is None or lon is None:
        return finish(None, 'no_in_state_gauge', None)

    if hybas_id is None or graph is None or int(hybas_id) not in graph.next_down:
        return finish(nearest_any, 'unmapped_basin_fallback', nearest_km)

    hybas_id = int(hybas_id)
    district_basin = graph.basin_of(hybas_id)

    # tier 1 - exactly the same polygon
    same_polygon = [g for g in in_state if g.hybas_id == hybas_id]
    if same_polygon:
        station, km = _nearest(same_polygon, lat, lon)
        return finish(station, 'same_subbasin', km, 0)

    # tier 2 - the location drains into the gauge's polygon
    downstream = {polygon: hops for polygon, hops in graph.downstream_ids(hybas_id, max_hops)}
    downstream_candidates = []
    for gauge in in_state:
        if gauge.hybas_id is not None and gauge.hybas_id in downstream:
            km = distance_km(lat, lon, gauge.lat, gauge.lon)
            if km <= downstream_max_km:
                downstream_candidates.append((km, gauge, downstream[gauge.hybas_id]))
    if downstream_candidates:
        downstream_candidates.sort(key=lambda item: (item[0], item[1].station))
        km, station, hops = downstream_candidates[0]
        return finish(station, 'same_flow_path_downstream', km, hops,
                      _alternatives(downstream_candidates, 'same_flow_path_downstream'))

    # tier 3 - the gauge drains into the location's polygon
    upstream = {polygon: hops for polygon, hops in graph.upstream_ids(hybas_id, max_hops)}
    upstream_candidates = []
    for gauge in in_state:
        if gauge.hybas_id is not None and gauge.hybas_id in upstream:
            km = distance_km(lat, lon, gauge.lat, gauge.lon)
            if km <= upstream_max_km:
                upstream_candidates.append((km, gauge, upstream[gauge.hybas_id]))
    if upstream_candidates:
        upstream_candidates.sort(key=lambda item: (item[0], item[1].station))
        km, station, hops = upstream_candidates[0]
        return finish(station, 'same_flow_path_upstream', km, hops,
                      _alternatives(upstream_candidates, 'same_flow_path_upstream'))

    # tier 4 - same MAIN_BAS watershed, different flow path
    if district_basin is not None:
        basin_candidates = [g for g in in_state
                            if g.hybas_id is not None
                            and graph.basin_of(g.hybas_id) == district_basin]
        if basin_candidates:
            station, km = _nearest(basin_candidates, lat, lon)
            return finish(station, 'same_main_basin', km)

    # tier 5 - nothing shares a watershed: keep the in-state gauge, flag it loudly
    return finish(nearest_any, 'cross_basin_state_fallback', nearest_km)


def _alternatives(candidates: Sequence[Tuple[float, Gauge, int]], tier: str
                  ) -> List[Dict[str, Any]]:
    """Up to three runners-up, so the choice can be audited rather than trusted."""
    out = []
    for km, gauge, hops in candidates[1:4]:
        out.append({'station': gauge.station, 'distance_km': round(km, 2),
                    'association_tier': tier, 'flow_hops': hops})
    return out


# -------------------------------------------------------------------------- diagnostics


def summarise(associations: Sequence[Association]) -> Dict[str, Any]:
    """Tier counts, reassignments and the honest quality split."""
    counts = {tier: 0 for tier in TIER_ORDER}
    reassigned = 0
    for association in associations:
        counts[association.tier] = counts.get(association.tier, 0) + 1
        reassigned += int(association.reassigned_from_euclidean)
    total = len(associations)
    connected = (counts.get('same_subbasin', 0) + counts.get('same_flow_path_downstream', 0)
                 + counts.get('same_flow_path_upstream', 0))
    return {
        'total': total,
        'tier_counts': counts,
        'hydrologically_connected': connected,
        'connected_share': round(connected / total, 4) if total else None,
        'same_basin_share': round((connected + counts.get('same_main_basin', 0)) / total, 4)
        if total else None,
        'reassigned_from_euclidean': reassigned,
        'cross_basin_fallback': counts.get('cross_basin_state_fallback', 0),
        'unmapped_basin_fallback': counts.get('unmapped_basin_fallback', 0),
        'no_gauge': counts.get('no_in_state_gauge', 0),
    }
