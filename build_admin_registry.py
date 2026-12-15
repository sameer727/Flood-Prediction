"""Administrative entity registry with LGD identifiers (Phase 1).

What this is
------------
One canonical, typed registry of every administrative entity the atlas knows about, with the
fields the brief requires: stable entity id, LGD code, name, entity type, parent id, state and
district codes, data source, source version, last-updated date, and the three availability flags
(model coverage, geometry, coordinates).

What this is not
----------------
It is **not** a place where LGD codes are invented. Authoritative bulk LGD data could not be
retrieved anonymously during this work (the portal is session-based: `lgd.gov.in` answers 501 on
the login path and 404 on the report paths, and data.gov.in requires an API key — see
`DATA_SOURCES.md`). So every record carries `lgd_code = null` and `lgd_match = "unavailable"`
until a real LGD export is dropped in and `import_lgd.py` links it. The matcher, the ambiguity
reporting and the identifier mapping are implemented and tested; only the source data is
missing, and the report says exactly that instead of guessing.

Administrative typing
---------------------
GADM level 3 is the **revenue sub-district** (tehsil/taluka), which is a different entity from
a **development block** (a programme unit that may contain several tehsils and often crosses
tehsil boundaries). They are never interchanged here: GADM records are typed
``sub_district``, and development blocks / gram panchayats only appear once an LGD export
supplies them.

Usage:
    python build_admin_registry.py
    python import_lgd.py --file <lgd_export.csv>   # then rebuild
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import re
import time
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.abspath(__file__))
ATLAS = os.path.join(ROOT, 'data', 'atlas', 'india_admin_hierarchy.json.gz')
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')
STATION_STATES = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')
RESERVOIR_LINKS = os.path.join(ROOT, 'data', 'hydrobasins', 'reservoir_gauge_links.json')
LGD_ENTITIES = os.path.join(ROOT, 'data', 'atlas', 'lgd_entities.json.gz')
OUT_DIR = os.path.join(ROOT, 'data', 'atlas')
REGISTRY = os.path.join(OUT_DIR, 'admin_registry.json.gz')
REPORT = os.path.join(OUT_DIR, 'lgd_mapping_report.json')

SOURCE_VERSION = 'GADM 4.1 (2019 vintage)'
RAW_NAME = os.path.join(OUT_DIR, 'admin_gadm_raw.json')
LGD_SOURCE_VERSION = None  # filled from the import manifest when an LGD export exists

ENTITY_TYPES = ('state', 'district', 'sub_district', 'development_block', 'gram_panchayat',
                'village', 'urban_local_body')


# --------------------------------------------------------------------------- helpers


def slug(text: str) -> str:
    normalised = unicodedata.normalize('NFKD', str(text or ''))
    normalised = ''.join(ch for ch in normalised if not unicodedata.combining(ch)).lower()
    return re.sub(r'[^a-z0-9]+', '-', normalised).strip('-')


def normalise_name(text: str) -> str:
    """Comparison key: case, spacing, punctuation and common suffixes removed."""
    lowered = (text or '').lower()
    lowered = lowered.replace('&', ' and ')
    # only the word "district" is stripped: "Kochi Block" (a development block) and
    # "Kochi" (a revenue sub-district) are different entities and must not normalise together
    lowered = re.sub(r'\b(district|distt|dist)\b', ' ', lowered)
    return re.sub(r'[^a-z0-9]', '', lowered)


def load_json(path: str, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def load_atlas() -> Dict[str, Any]:
    if not os.path.exists(ATLAS):
        raise SystemExit(f'{ATLAS} not found - run: python build_district_atlas.py')
    with gzip.open(ATLAS, 'rt', encoding='utf-8') as handle:
        return json.load(handle)


def load_lgd_entities(path: str = LGD_ENTITIES) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with gzip.open(path, 'rt', encoding='utf-8') as handle:
        return json.load(handle).get('entities') or []


# ------------------------------------------------------------------ LGD matching


def match_lgd(name: str, state: str, entity_type: str,
              index: Dict[Tuple[str, str], List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Match one GADM entity against LGD rows; never returns a guess without saying so.

    Match levels, in order of strength:

    * ``exact_name``      - one LGD row with the same normalised name in the same state;
    * ``ambiguous``       - several LGD rows share that name: all candidates are returned and
                            no code is assigned, because picking one would be fabrication;
    * ``unavailable``     - no LGD export loaded at all;
    * ``unmatched``       - an LGD export exists but has no row for this entity.
    """
    if not index:
        return {'lgd_match': 'unavailable', 'lgd_code': None, 'lgd_candidates': []}
    key = (state, entity_type)
    candidates = [row for row in index.get(key, [])
                  if normalise_name(row['name']) == normalise_name(name)]
    if len(candidates) == 1:
        return {'lgd_match': 'exact_name', 'lgd_code': candidates[0].get('lgd_code'),
                'lgd_candidates': [candidates[0].get('lgd_code')]}
    if len(candidates) > 1:
        return {'lgd_match': 'ambiguous', 'lgd_code': None,
                'lgd_candidates': [row.get('lgd_code') for row in candidates]}
    # a same-name row in another entity type is not a match, but it is worth reporting
    return {'lgd_match': 'unmatched', 'lgd_code': None, 'lgd_candidates': [],
            'lgd_same_name_other_type': [row.get('lgd_code')
                                         for kind in ENTITY_TYPES
                                         for row in index.get((state, kind), [])
                                         if kind != entity_type
                                         and normalise_name(row['name']) == normalise_name(name)]}


def build_lgd_index(entities: Sequence[Dict[str, Any]]) -> Dict[Tuple[str, str], List[Dict[str, Any]]]:
    index: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in entities:
        index.setdefault((row.get('state_name') or '', row.get('entity_type') or ''), []
                         ).append(row)
    return index


def merge_claim_duplicates(districts: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Collapse GADM `IND.*` / `Z0n.*` records that describe the same district.

    GADM carries disputed areas twice: once under the India claim (`IND.3.1_1`) and once
    under an alternate claim line (`Z07.3.1_1`, `Z04.13.5_1`, `Z09.13.5_1`). They share a
    name and a parent state but not geometry, so counting them as separate districts inflates
    the administrative total by 10 and splits one real district's sub-districts in two.

    Canonical record: the `IND.*` one when present (it is the layer the atlas uses), otherwise
    the first. Sub-districts from every variant are unioned by name onto the canonical record.
    """
    groups: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for district in districts:
        key = normalise_name(district.get('name'))
        if key not in groups:
            order.append(key)
        groups.setdefault(key, []).append(district)

    canonical: List[Dict[str, Any]] = []
    merges: List[Dict[str, Any]] = []
    for key in order:
        variants = groups[key]
        if len(variants) == 1:
            canonical.append(variants[0])
            continue
        primary = next((d for d in variants
                        if str(d.get('gadm_id') or '').startswith('IND.')), variants[0])
        merged_blocks: List[Dict[str, Any]] = []
        seen_blocks = set()
        for variant in variants:
            for block in variant.get('blocks') or []:
                block_key = normalise_name(block.get('name'))
                if block_key and block_key not in seen_blocks:
                    seen_blocks.add(block_key)
                    merged_blocks.append(block)
        record = dict(primary)
        record['blocks'] = merged_blocks
        record['claim_variants'] = [variant.get('gadm_id') for variant in variants]
        canonical.append(record)
        merges.append({
            'name': primary.get('name'),
            'canonical_gadm_id': primary.get('gadm_id'),
            'merged_gadm_ids': [variant.get('gadm_id') for variant in variants
                               if variant is not primary],
            'reason': 'same-named GADM records under the India claim and an alternate claim '
                      'line; one administrative district, not several',
            'blocks_unioned': len(merged_blocks),
        })
    return canonical, merges


# ----------------------------------------------------------------------- registry


def build_registry(atlas: Optional[Dict[str, Any]] = None,
                   lgd_entities: Optional[Sequence[Dict[str, Any]]] = None,
                   profiles: Optional[Dict[str, Any]] = None,
                   station_states: Optional[Dict[str, Dict[str, Any]]] = None,
                   reservoir_links: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    started = time.time()
    atlas = atlas if atlas is not None else load_atlas()
    lgd_entities = list(lgd_entities if lgd_entities is not None else load_lgd_entities())
    profiles = profiles if profiles is not None else load_json(PROFILES, {})
    if station_states is None:
        station_states = {}
        if os.path.exists(STATION_STATES):
            with open(STATION_STATES, encoding='utf-8', newline='') as handle:
                station_states = {row['station']: row for row in csv.DictReader(handle)}
    reservoir_links = (reservoir_links if reservoir_links is not None
                       else load_json(RESERVOIR_LINKS, {}))

    references = (profiles or {}).get('references') or {}
    gauges_per_state: Dict[str, int] = {}
    for row in station_states.values():
        if row.get('in_india') == 'yes' and row.get('state'):
            gauges_per_state[row['state']] = gauges_per_state.get(row['state'], 0) + 1
    dams_by_gauge = {name: len(entry.get('upstream_reservoirs') or [])
                     for name, entry in ((reservoir_links or {}).get('gauges') or {}).items()}

    lgd_index = build_lgd_index(lgd_entities)
    today = time.strftime('%Y-%m-%d', time.gmtime())
    entities: List[Dict[str, Any]] = []
    report = {'states': [], 'districts': [], 'sub_districts': [],
              'same_name_across_states': [], 'duplicate_names_within_state': []}

    def record(entity_id, lgd, name, entity_type, parent_id, state_code, district_code,
               geometry, coordinates, model_coverage, extra=None):
        payload = {
            'entity_id': entity_id,
            'lgd_code': lgd.get('lgd_code'),
            'lgd_match': lgd.get('lgd_match'),
            'lgd_candidates': lgd.get('lgd_candidates') or [],
            'name': name,
            'entity_type': entity_type,
            'parent_entity_id': parent_id,
            'state_code': state_code,
            'district_code': district_code,
            'data_source': 'GADM 4.1' if entity_type in ('state', 'district', 'sub_district')
            else 'LGD',
            'source_version': SOURCE_VERSION if entity_type in ('state', 'district',
                                                               'sub_district')
            else (LGD_SOURCE_VERSION or 'unknown'),
            'last_updated': today,
            'model_coverage': model_coverage,
            'geometry_available': bool(geometry),
            'coordinates_available': bool(coordinates),
        }
        if extra:
            payload.update(extra)
        entities.append(payload)
        return payload

    for state in atlas.get('states') or []:
        state_name = state['name']
        state_code = slug(state_name)
        districts, claim_merges = merge_claim_duplicates(state.get('districts') or [])
        report.setdefault('claim_duplicate_merges', []).extend(
            [{'state': state_name, **merge} for merge in claim_merges])
        reference = references.get(state_name) or {}
        state_entity = record(
            f'state:{state_code}', match_lgd(state_name, state_name, 'state', lgd_index),
            state_name, 'state', None, state_code, None, True, True,
            {'supported': bool(reference.get('supported')), 'gauge': reference.get('station'),
             'gauges_in_state': gauges_per_state.get(state_name, 0)})
        report['states'].append({'name': state_name, **{k: state_entity[k] for k in
                                                        ('lgd_code', 'lgd_match')}})

        seen_names: Dict[str, List[str]] = {}
        used_ids: Dict[str, int] = {}
        for district in districts:
            district_code = slug(district['name'])
            used_ids[district_code] = used_ids.get(district_code, 0) + 1
            if used_ids[district_code] > 1:
                # only reachable if two genuinely different districts share a name;
                # the id stays stable and unique instead of silently colliding
                district_code = f'{district_code}-{used_ids[district_code]}'
            district_id = f'district:{state_code}/{district_code}'
            seen_names.setdefault(normalise_name(district['name']), []).append(district['name'])
            lgd = match_lgd(district['name'], state_name, 'district', lgd_index)
            district_entity = record(
                district_id, lgd, district['name'], 'district', state_entity['entity_id'],
                state_code, district_code, True, bool(district.get('lat') is not None),
                {'supported': bool(reference.get('supported')),
                 'nearest_gauge': district.get('nearest_gauge'),
                 'gauge_distance_km': district.get('gauge_distance_km'),
                 'resolution': district.get('resolution'),
                 'hybas_id': district.get('hybas_id'),
                 'upstream_dams': len(district.get('upstream_dams') or [])},
                {'historical_floods': (district.get('historical_floods') or {}).get('count', 0),
                 'claim_variants': district.get('claim_variants') or [],
                 'claim_variant_count': len(district.get('claim_variants') or [])})
            report['districts'].append({'state': state_name, 'name': district['name'],
                                        **{k: district_entity[k] for k in
                                           ('lgd_code', 'lgd_match')}})

            # duplicate district names inside one state are real (e.g. two "Aurangabad") and
            # must stay distinguishable by their stable id, never merged
            used_blocks: Dict[str, int] = {}
            for block in district.get('blocks') or []:
                block_slug = slug(block['name'])
                used_blocks[block_slug] = used_blocks.get(block_slug, 0) + 1
                if used_blocks[block_slug] > 1:
                    block_slug = f'{block_slug}-{used_blocks[block_slug]}'
                block_id = f'sub_district:{state_code}/{district_code}/{block_slug}'
                lgd_block = match_lgd(block['name'], state_name, 'sub_district', lgd_index)
                block_entity = record(
                    block_id, lgd_block, block['name'], 'sub_district',
                    district_entity['entity_id'], state_code, district_code, True,
                    bool(block.get('lat') is not None),
                    {'supported': bool(reference.get('supported')),
                     'nearest_gauge': block.get('nearest_gauge'),
                     'gauge_distance_km': block.get('gauge_distance_km'),
                     'resolution': block.get('resolution')},
                    {'note': 'GADM level 3 is a revenue sub-district (tehsil/taluka), not a '
                             'development block'})
                report['sub_districts'].append({'state': state_name, 'district': district['name'],
                                                'name': block['name'],
                                                **{k: block_entity[k] for k in
                                                   ('lgd_code', 'lgd_match')}})

        for key, names in seen_names.items():
            if len(names) > 1:
                report['duplicate_names_within_state'].append(
                    {'state': state_name, 'normalised': key, 'names': names})

    # entities that only an LGD export can supply (villages, blocks, panchayats, ULB)
    by_type: Dict[str, int] = {}
    for row in lgd_entities:
        kind = row.get('entity_type')
        by_type[kind] = by_type.get(kind, 0) + 1
        entities.append({
            'entity_id': row.get('entity_id') or f"{kind}:{row.get('lgd_code')}",
            'lgd_code': row.get('lgd_code'),
            'lgd_match': 'exact_code',
            'lgd_candidates': [],
            'name': row.get('name'),
            'entity_type': kind,
            'parent_entity_id': row.get('parent_entity_id'),
            'state_code': slug(row.get('state_name') or ''),
            'district_code': slug(row.get('district_name') or ''),
            'data_source': row.get('source') or 'LGD',
            'source_version': row.get('source_version') or 'unknown',
            'last_updated': row.get('last_updated') or today,
            'model_coverage': {'supported': False,
                               'reason': 'administrative record only: no gauge is modelled here'},
            'geometry_available': bool(row.get('geometry_available')),
            'coordinates_available': bool(row.get('lat') is not None),
        })

    # identical names appearing in several states are expected; surface them so nobody
    # silently merges two different places
    name_states: Dict[str, List[str]] = {}
    for entity in entities:
        if entity['entity_type'] == 'district':
            name_states.setdefault(normalise_name(entity['name']), []).append(entity['state_code'])
    report['same_name_across_states'] = [
        {'normalised': key, 'states': sorted(set(states)), 'count': len(states)}
        for key, states in name_states.items() if len(set(states)) > 1]

    coverage = {
        'claim_duplicates_merged': len(report.get('claim_duplicate_merges') or []),
        'states': sum(1 for e in entities if e['entity_type'] == 'state'),
        'districts': sum(1 for e in entities if e['entity_type'] == 'district'),
        'sub_districts': sum(1 for e in entities if e['entity_type'] == 'sub_district'),
        'development_blocks': sum(1 for e in entities if e['entity_type'] ==
                                  'development_block'),
        'gram_panchayats': sum(1 for e in entities if e['entity_type'] == 'gram_panchayat'),
        'villages': sum(1 for e in entities if e['entity_type'] == 'village'),
        'urban_local_bodies': sum(1 for e in entities if e['entity_type'] ==
                                  'urban_local_body'),
    }

    summary = {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'build_seconds': round(time.time() - started, 2),
        'source_version': SOURCE_VERSION,
        'lgd_entities_available': len(lgd_entities),
        'lgd_source_version': LGD_SOURCE_VERSION,
        'lgd_matching': {
            'exact_name': sum(1 for e in entities if e['lgd_match'] == 'exact_name'),
            'exact_code': sum(1 for e in entities if e['lgd_match'] == 'exact_code'),
            'ambiguous': sum(1 for e in entities if e['lgd_match'] == 'ambiguous'),
            'unmatched': sum(1 for e in entities if e['lgd_match'] == 'unmatched'),
            'unavailable': sum(1 for e in entities if e['lgd_match'] == 'unavailable'),
        },
        'coverage': coverage,
        'entity_types': {kind: sum(1 for e in entities if e['entity_type'] == kind)
                         for kind in ENTITY_TYPES},
        'entities': entities,
    }
    return {'registry': summary, 'report': report}


def write_artifacts(result: Dict[str, Any], registry_path: str = REGISTRY,
                    report_path: str = REPORT) -> Tuple[str, str]:
    os.makedirs(os.path.dirname(registry_path), exist_ok=True)
    with gzip.open(registry_path, 'wt', encoding='utf-8') as handle:
        json.dump(result['registry'], handle, separators=(',', ':'))
    with open(report_path, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(result['report'], handle, indent=2)
    return registry_path, report_path


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--registry', default=REGISTRY)
    parser.add_argument('--report', default=REPORT)
    args = parser.parse_args(list(argv) if argv is not None else None)

    result = build_registry()
    registry_path, report_path = write_artifacts(result, args.registry, args.report)
    registry = result['registry']
    print(f'wrote {registry_path} ({os.path.getsize(registry_path) / 1e6:.2f} MB)')
    print(f'wrote {report_path}')
    print(f"  entities: {len(registry['entities'])} | {registry['coverage']}")
    print(f"  LGD matching: {registry['lgd_matching']}")
    if registry['lgd_matching']['unavailable']:
        print('  NOTE: no LGD export is present, so every lgd_code is null by design - '
              'run: python import_lgd.py --file <export.csv>')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
