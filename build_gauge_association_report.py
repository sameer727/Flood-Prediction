"""Association diagnostics for the atlas (Phase 3).

Reads the built atlas artifact and writes ``data/atlas/gauge_association_report.json``: the
five-tier breakdown, every reassignment away from the Euclidean answer, the locations with no
HydroBASINS polygon, and per-state coverage.

Nothing here redistributes geometry. The report holds names, tiers, distances and counts only,
which is why it can ship in a release while the atlas artifact itself cannot (GADM terms - see
DATA_LICENSES.md).

    python build_gauge_association_report.py
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import time
from typing import Any, Dict, List, Optional

import gauge_association as gaa

ROOT = os.path.dirname(os.path.abspath(__file__))
ATLAS = os.path.join(ROOT, 'data', 'atlas', 'india_admin_hierarchy.json.gz')
OUT = os.path.join(ROOT, 'data', 'atlas', 'gauge_association_report.json')

LEVELS = ('district', 'sub_district')
FIELDS = ('association_tier', 'association_confidence', 'association_reason', 'flow_hops',
          'same_main_basin', 'cross_basin_fallback', 'nearest_gauge', 'nearest_euclidean_gauge',
          'nearest_euclidean_km', 'gauge_distance_km', 'reassigned_from_euclidean', 'hybas_id')


def load_atlas(path: str = ATLAS) -> Dict[str, Any]:
    if not os.path.exists(path):
        raise SystemExit(f'{path} missing - run: python build_district_atlas.py')
    with gzip.open(path, 'rt', encoding='utf-8') as handle:
        return json.load(handle)


def _rows(atlas: Dict[str, Any], level: str):
    for state in atlas.get('states') or []:
        for district in state.get('districts') or []:
            if level == 'district':
                yield state['name'], district['name'], None, district
            else:
                for block in district.get('blocks') or []:
                    yield state['name'], district['name'], block['name'], block


def _summary(atlas: Dict[str, Any], level: str) -> Dict[str, Any]:
    counts: Dict[str, int] = {tier: 0 for tier in gaa.TIER_ORDER}
    reassigned: List[Dict[str, Any]] = []
    unmapped: List[Dict[str, Any]] = []
    per_state: Dict[str, Dict[str, int]] = {}
    distance_deltas: List[float] = []
    for state_name, district_name, block_name, row in _rows(atlas, level):
        tier = row.get('association_tier') or 'no_in_state_gauge'
        counts[tier] = counts.get(tier, 0) + 1
        per_state.setdefault(state_name, {}).setdefault(tier, 0)
        per_state[state_name][tier] += 1
        if row.get('reassigned_from_euclidean'):
            before = row.get('nearest_euclidean_km')
            after = row.get('gauge_distance_km')
            delta = (round(after - before, 1)
                     if isinstance(before, (int, float)) and isinstance(after, (int, float))
                     else None)
            if delta is not None:
                distance_deltas.append(delta)
            reassigned.append({
                'state': state_name, 'district': district_name, 'sub_district': block_name,
                'previous_gauge_euclidean': row.get('nearest_euclidean_gauge'),
                'previous_distance_km': round(before, 1) if isinstance(before, (int, float))
                else None,
                'new_gauge': row.get('nearest_gauge'),
                'new_distance_km': round(after, 1) if isinstance(after, (int, float)) else None,
                'km_delta': delta,
                'new_tier': tier,
                'flow_hops': row.get('flow_hops'),
                'same_main_basin': row.get('same_main_basin'),
            })
        if tier == 'unmapped_basin_fallback':
            unmapped.append({'state': state_name, 'district': district_name,
                             'sub_district': block_name, 'hybas_id': row.get('hybas_id'),
                             'gauge': row.get('nearest_gauge')})
    total = sum(counts.values())
    connected = (counts.get('same_subbasin', 0) + counts.get('same_flow_path_downstream', 0)
                 + counts.get('same_flow_path_upstream', 0))
    return {
        'total': total,
        'tier_counts': counts,
        'hydrologically_connected': connected,
        'connected_share': round(connected / total, 4) if total else None,
        'same_basin_share': round((connected + counts.get('same_main_basin', 0)) / total, 4)
        if total else None,
        'reassigned_count': len(reassigned),
        'reassigned_share': round(len(reassigned) / total, 4) if total else None,
        'average_km_penalty_when_reassigned': round(sum(distance_deltas) / len(distance_deltas), 1)
        if distance_deltas else None,
        'largest_km_penalty': max(distance_deltas) if distance_deltas else None,
        'reassigned_examples': sorted(reassigned,
                                      key=lambda item: -(item['km_delta'] or 0))[:10],
        'unmapped_basin_fallback': unmapped,
        'per_state': {state: dict(sorted(tiers.items()))
                      for state, tiers in sorted(per_state.items())},
    }


def build(atlas: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    started = time.time()
    atlas = atlas if atlas is not None else load_atlas()
    return {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'build_seconds': round(time.time() - started, 2),
        'method': ('HydroBASINS level-07 directed graph: HYBAS_ID for the sub-basin, NEXT_DOWN '
                   'for flow direction, MAIN_BAS for watershed grouping. Tiers are ordered '
                   'same_subbasin > same_flow_path_downstream > same_flow_path_upstream > '
                   'same_main_basin > cross_basin_state_fallback. Within a tier the closest '
                   'in-state gauge wins, alphabetical station as tie-break.'),
        'limits': {
            'distance_cap_downstream_km': gaa.DOWNSTREAM_MAX_KM,
            'distance_cap_upstream_km': gaa.UPSTREAM_MAX_KM,
            'max_flow_hops': gaa.MAX_FLOW_HOPS,
            'hydro_rivers_installed': False,
            'network_distance_km': 'null everywhere: reach geometry is not installed, so no '
                                   'kilometre distance along the river network is claimed',
            'state_boundary_rule': 'never crossed for the selected gauge; a cross-watershed '
                                   'in-state gauge is used instead and flagged',
        },
        'licence_note': ('Names, tiers, distances and counts only. No GADM geometry, no '
                         'HydroBASINS polygons. See DATA_LICENSES.md.'),
        'levels': {level: _summary(atlas, level) for level in LEVELS},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--atlas', default=ATLAS)
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args(argv)

    payload = build(load_atlas(args.atlas))
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(payload, handle, indent=2)

    print(f'wrote {args.out} ({os.path.getsize(args.out) / 1e3:.1f} kB)')
    for level, summary in payload['levels'].items():
        print(f"\n{level}: {summary['total']} locations, "
              f"{summary['hydrologically_connected']} connected "
              f"({summary['connected_share']:.1%}), "
              f"same-basin {summary['same_basin_share']:.1%}")
        for tier in gaa.TIER_ORDER:
            count = summary['tier_counts'].get(tier, 0)
            if count:
                print(f'   {tier:<30} {count:>5}')
        print(f"   reassigned away from the Euclidean gauge: {summary['reassigned_count']} "
              f"(mean +{summary['average_km_penalty_when_reassigned']} km)")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
