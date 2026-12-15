"""Read-only access to the committed State -> District -> Block atlas.

The artifact is a gzipped JSON built by ``build_district_atlas.py``. It is loaded once and
kept in memory (parsing is ~40 ms, well under the 150 ms budget), and every record already
carries the honest spatial metadata: the nearest gauge **inside the same state**, the
distance to it, a resolution tier, the HydroBASINS id and any upstream dams.

Nothing here invents data. A level with no source (villages, when no LGD/DataMeet file was
supplied) returns an empty list plus a `note` saying why.
"""
from __future__ import annotations

import gzip
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.abspath(__file__))
ARTIFACT = os.path.join(ROOT, 'data', 'atlas', 'india_admin_hierarchy.json.gz')
POLICY = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')

_CACHE: Dict[str, Any] = {'loaded_at': 0.0, 'mtime': None, 'payload': None}
SEARCH_LIMIT_DEFAULT = 20
SEARCH_LIMIT_MAX = 50
MIN_QUERY = 2

TIER_LABELS = {
    'local_gauge': 'Local gauge',
    'regional_basin_proxy': 'Regional basin proxy',
    'distant_state_proxy': 'Distant state proxy',
    'no_in_state_gauge': 'No in-state gauge',
}

# Hydrological association categories from gauge_association.py. These are *categories*
# describing how the gauge relates to the place, never validated confidence percentages.
ASSOCIATION_LABELS = {
    'same_subbasin': 'Same sub-basin gauge',
    'same_flow_path_downstream': 'Gauge downstream on the same flow path',
    'same_flow_path_upstream': 'Gauge upstream on the same flow path',
    'same_main_basin': 'Same river basin, different flow path',
    'cross_basin_state_fallback': 'Different watershed (in-state fallback)',
    'unmapped_basin_fallback': 'No drainage polygon: distance only',
    'no_in_state_gauge': 'No gauge association available',
}

ASSOCIATION_WARNING = ('This location inherits contextual information from nearby or '
                       'hydrologically associated gauges. It does not have an independently '
                       'validated local flood forecast.')

ASSOCIATION_FIELDS = ('association_tier', 'association_confidence', 'association_reason',
                      'flow_hops', 'same_main_basin', 'cross_basin_fallback',
                      'reassigned_from_euclidean', 'nearest_euclidean_gauge',
                      'nearest_euclidean_km', 'limitations')


def load(force: bool = False) -> Dict[str, Any]:
    """Load and memoise the artifact; reloads automatically if the file changes."""
    path = ARTIFACT
    if not os.path.exists(path):
        return {'available': False, 'reason': 'atlas artifact missing',
                'note': ('run: python fetch_admin_boundaries.py && python '
                        'build_district_atlas.py (GADM data is not redistributed)'), 'states': []}
    mtime = os.path.getmtime(path)
    if (not force and _CACHE['payload'] is not None and _CACHE['mtime'] == mtime):
        return _CACHE['payload']
    with gzip.open(path, 'rt', encoding='utf-8') as handle:
        payload = json.load(handle)
    payload['available'] = True
    _CACHE.update({'loaded_at': time.monotonic(), 'mtime': mtime, 'payload': payload})
    return payload


def load_ms() -> float:
    if _CACHE['payload'] is None:
        load()
    start = time.perf_counter()
    load()
    return round((time.perf_counter() - start) * 1000, 2)


def state_names() -> List[str]:
    return [state['name'] for state in load().get('states') or []]


def _find_state(payload: Dict[str, Any], state: str) -> Optional[Dict[str, Any]]:
    wanted = (state or '').strip().lower()
    for entry in payload.get('states') or []:
        if entry['name'].lower() == wanted:
            return entry
    return None


def _find_child(children: List[Dict[str, Any]], name: str) -> Optional[Dict[str, Any]]:
    wanted = (name or '').strip().lower()
    for entry in children:
        if (entry.get('name') or '').lower() == wanted:
            return entry
    return None


def _public(item: Dict[str, Any], keep_events: bool = False) -> Dict[str, Any]:
    """Strip the heavy nested children but keep their counts, so a listing stays useful."""
    clone = dict(item)
    blocks = clone.pop('blocks', None) or []
    clone.pop('districts', None)
    clone.pop('states', None)
    if blocks:
        clone['block_count'] = len(blocks)
        clone['village_count'] = sum(len(block.get('villages') or []) for block in blocks)
    floods = clone.get('historical_floods')
    if isinstance(floods, dict) and 'count' in floods:
        clone['historical_flood_count'] = floods.get('count')
    if not keep_events:
        clone.pop('historical_floods', None)
    if 'resolution' in clone:
        clone['resolution_label'] = TIER_LABELS.get(clone['resolution'],
                                                    clone['resolution'])
    return clone


def hierarchy(state: Optional[str] = None, district: Optional[str] = None,
              block: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Cascading children at whichever level the caller asked for.

    Returns ``(payload, error)``; ``error`` is a message suitable for a 404.
    """
    payload = load()
    if not payload.get('available'):
        return None, payload.get('reason') or 'atlas unavailable'

    if not state:
        states = []
        for entry in payload['states']:
            districts = entry.get('districts') or []
            states.append({
                'name': entry['name'],
                'districts': len(districts),
                'blocks': sum(len(item.get('blocks') or []) for item in districts),
                'villages': sum(len(block.get('villages') or []) for item in districts
                                for block in (item.get('blocks') or [])),
                'historical_events': entry.get('historical_events') or {},
            })
        return {'level': 'states', 'count': len(states), 'states': states,
                'village_layer': payload.get('village_layer')}, None

    state_entry = _find_state(payload, state)
    if state_entry is None:
        return None, f'unknown state: {state}'

    if not district:
        districts = [_public(item) for item in state_entry.get('districts') or []]
        return {'level': 'districts', 'state': state_entry['name'],
                'count': len(districts), 'districts': districts,
                'historical_events': state_entry.get('historical_events') or {}}, None

    district_entry = _find_child(state_entry.get('districts') or [], district)
    if district_entry is None:
        return None, f'unknown district in {state_entry["name"]}: {district}'

    if not block:
        blocks = [_public(item) for item in district_entry.get('blocks') or []]
        return {'level': 'blocks', 'state': state_entry['name'],
                'district': district_entry['name'], 'count': len(blocks), 'blocks': blocks,
                'district_resolution': district_entry.get('resolution'),
                'village_layer': payload.get('village_layer')}, None

    block_entry = _find_child(district_entry.get('blocks') or [], block)
    if block_entry is None:
        return None, f'unknown block in {district_entry["name"]}: {block}'
    villages = block_entry.get('villages') or []
    return {'level': 'villages', 'state': state_entry['name'],
            'district': district_entry['name'], 'block': block_entry['name'],
            'count': len(villages), 'villages': villages,
            'note': None if villages else payload.get('village_layer')}, None


def search(query: str, limit: int = SEARCH_LIMIT_DEFAULT) -> Dict[str, Any]:
    """Case-insensitive prefix-then-substring search across every level."""
    text = (query or '').strip()
    if len(text) < MIN_QUERY:
        return {'query': text, 'results': [], 'count': 0,
                'error': f'query must be at least {MIN_QUERY} characters'}
    limit = max(1, min(int(limit or SEARCH_LIMIT_DEFAULT), SEARCH_LIMIT_MAX))
    needle = text.lower()
    hits: List[Tuple[int, int, Dict[str, Any]]] = []

    def add(name: str, level: str, path: List[str], extra: Optional[Dict[str, Any]] = None):
        lowered = (name or '').lower()
        if needle not in lowered:
            return
        # prefix matches rank above mid-word matches
        rank = 0 if lowered.startswith(needle) else 1
        item = {'name': name, 'level': level, 'path': path}
        if extra:
            item.update({key: value for key, value in extra.items() if value is not None})
        hits.append((rank, len(lowered), item))

    for state_entry in load().get('states') or []:
        add(state_entry['name'], 'state', [state_entry['name']])
        for district_entry in state_entry.get('districts') or []:
            add(district_entry['name'], 'district',
                [state_entry['name'], district_entry['name']],
                {'gauge': district_entry.get('nearest_gauge'),
                 'gauge_distance_km': district_entry.get('gauge_distance_km'),
                 'resolution': district_entry.get('resolution')})
            for block_entry in district_entry.get('blocks') or []:
                add(block_entry['name'], 'block',
                    [state_entry['name'], district_entry['name'], block_entry['name']],
                    {'gauge': block_entry.get('nearest_gauge')})
                for village in block_entry.get('villages') or []:
                    add(village['name'], 'village',
                        [state_entry['name'], district_entry['name'],
                         block_entry['name'], village['name']])

    hits.sort(key=lambda item: (item[0], item[1]))
    results = [item[2] for item in hits[:limit]]
    return {'query': text, 'results': results, 'count': len(results),
            'truncated': len(hits) > limit, 'total_matches': len(hits)}


def policy_cutoffs(state: Optional[str]) -> Dict[str, Any]:
    """State decision-policy values, read from the artifact (never re-fitted here)."""
    if not os.path.exists(POLICY):
        return {}
    try:
        with open(POLICY, encoding='utf-8') as handle:
            policy = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    entry = (policy.get('states') or {}).get(state or '') or {}
    overall = policy.get('overall') or {}
    conformal = policy.get('conformal') or {}
    return {
        'state_cost_cutoff': entry.get('cost_cutoff'),
        'state_f2_cutoff': entry.get('f2_cutoff'),
        'state_cutoff_source': entry.get('cutoff_source'),
        'state_validation_positives': entry.get('flood_days'),
        'overall_cost_cutoff': overall.get('cost_cutoff'),
        'conformal_half_width': conformal.get('half_width'),
    }


def association_block(node: Dict[str, Any]) -> Dict[str, Any]:
    """Hydrological association of one atlas node, labelled rather than scored.

    A node built before this phase carries no association fields; it then reports
    ``available: False`` with the reason, instead of silently claiming connectivity.
    """
    tier = node.get('association_tier')
    if not tier:
        return {'available': False,
                'reason': 'this artifact predates basin-aware association; rebuild the atlas'}
    return {
        'available': True,
        'tier': tier,
        'label': ASSOCIATION_LABELS.get(tier, tier),
        'confidence': node.get('association_confidence'),
        'reason': node.get('association_reason'),
        'flow_hops': node.get('flow_hops'),
        'same_main_basin': node.get('same_main_basin'),
        'cross_basin_fallback': node.get('cross_basin_fallback'),
        'network_distance_km': node.get('network_distance_km'),
        'nearest_euclidean_gauge': node.get('nearest_euclidean_gauge'),
        'nearest_euclidean_km': node.get('nearest_euclidean_km'),
        'reassigned_from_euclidean': node.get('reassigned_from_euclidean'),
        'limitations': node.get('limitations') or [],
        'warning': ASSOCIATION_WARNING,
    }


def hydrology(state: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Per-state association summary: how well each state is covered by connected gauges."""
    payload = load()
    if not payload.get('available'):
        return None, payload.get('reason') or 'atlas unavailable'
    report_path = os.path.join(ROOT, 'data', 'atlas', 'gauge_association_report.json')
    report = None
    if os.path.exists(report_path):
        with open(report_path, encoding='utf-8') as handle:
            report = json.load(handle)
    states = payload.get('states') or []
    if state:
        match = _find_state(payload, state)
        if match is None:
            return None, f'unknown state: {state}'
        states = [match]
    rows = []
    for state_entry in states:
        counts: Dict[str, int] = {}
        penalties = []
        for district in state_entry.get('districts') or []:
            tier = district.get('association_tier') or 'no_in_state_gauge'
            counts[tier] = counts.get(tier, 0) + 1
            if district.get('reassigned_from_euclidean'):
                before, after = (district.get('nearest_euclidean_km'),
                                 district.get('gauge_distance_km'))
                if isinstance(before, (int, float)) and isinstance(after, (int, float)):
                    penalties.append(after - before)
        total = sum(counts.values())
        connected = sum(counts.get(tier, 0) for tier in
                        ('same_subbasin', 'same_flow_path_downstream',
                         'same_flow_path_upstream'))
        rows.append({
            'state': state_entry['name'],
            'districts': total,
            'tier_counts': counts,
            'connected_share': round(connected / total, 3) if total else None,
            'same_basin_share': round((connected + counts.get('same_main_basin', 0)) / total, 3)
            if total else None,
            'reassigned_from_euclidean': len(penalties),
            'mean_km_penalty': round(sum(penalties) / len(penalties), 1) if penalties else None,
        })
    rows.sort(key=lambda row: (-(row['connected_share'] or 0), row['state']))
    return {
        'states': rows,
        'tiers': list(ASSOCIATION_LABELS),
        'labels': ASSOCIATION_LABELS,
        'limits': (report or {}).get('limits') or {},
        'licence_note': (report or {}).get('licence_note'),
        'warning': ASSOCIATION_WARNING,
    }, None


def detail(state: Optional[str] = None, district: Optional[str] = None,
           block: Optional[str] = None, village: Optional[str] = None
           ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Full profile for one locality: path, gauge, tier, dams, floods, cutoffs."""
    payload = load()
    if not payload.get('available'):
        return None, payload.get('reason') or 'atlas unavailable'
    if not state:
        return None, 'state is required'

    state_entry = _find_state(payload, state)
    if state_entry is None:
        return None, f'unknown state: {state}'

    path = [state_entry['name']]
    node: Dict[str, Any] = state_entry
    resolution = None
    gauge = None
    distance = None
    dams: List[Dict[str, Any]] = []
    hybas = None
    floods = state_entry.get('historical_events') or {'count': 0}

    if district:
        district_entry = _find_child(state_entry.get('districts') or [], district)
        if district_entry is None:
            return None, f'unknown district in {state_entry["name"]}: {district}'
        path.append(district_entry['name'])
        node = district_entry
        resolution = district_entry.get('resolution')
        gauge = district_entry.get('nearest_gauge')
        distance = district_entry.get('gauge_distance_km')
        dams = district_entry.get('upstream_dams') or []
        hybas = district_entry.get('hybas_id')
        floods = district_entry.get('historical_floods') or {'count': 0}

        if block:
            block_entry = _find_child(district_entry.get('blocks') or [], block)
            if block_entry is None:
                return None, f'unknown block in {district_entry["name"]}: {block}'
            path.append(block_entry['name'])
            node = block_entry
            resolution = block_entry.get('resolution') or resolution
            gauge = block_entry.get('nearest_gauge') or gauge
            distance = (block_entry.get('gauge_distance_km')
                        if block_entry.get('gauge_distance_km') is not None else distance)
            hybas = block_entry.get('hybas_id') or hybas

            if village:
                village_entry = _find_child(block_entry.get('villages') or [], village)
                if village_entry is None:
                    return None, (f'unknown village in {block_entry["name"]}: {village} '
                                  f'({payload.get("village_layer")})')
                path.append(village_entry['name'])
                node = village_entry
                resolution = village_entry.get('resolution') or resolution
                gauge = village_entry.get('nearest_gauge') or gauge
                distance = (village_entry.get('gauge_distance_km')
                            if village_entry.get('gauge_distance_km') is not None else distance)

    return {
        'path': path,
        'level': ('state' if len(path) == 1 else 'district' if len(path) == 2 else
                  'block' if len(path) == 3 else 'village'),
        'coordinates': {'lat': node.get('lat'), 'lon': node.get('lon')},
        'nearest_gauge': gauge,
        'gauge_distance_km': distance,
        'resolution': resolution,
        'resolution_label': TIER_LABELS.get(resolution, resolution),
        'state_reference_gauge': state_entry.get('districts') and None,
        'hybas_id': hybas,
        'upstream_dams': dams,
        'historical_floods': floods,
        'association': association_block(node),
        'association_tier': node.get('association_tier'),
        'association_label': ASSOCIATION_LABELS.get(node.get('association_tier'),
                                                    node.get('association_tier')),
        'association_warning': ASSOCIATION_WARNING,
        'policy': policy_cutoffs(state_entry['name']),
        'village_layer': payload.get('village_layer'),
        'source': payload.get('source'),
    }, None
