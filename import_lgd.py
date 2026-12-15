"""Import an LGD administrative export into the registry (Phase 1).

The Local Government Directory is the authoritative Indian source for administrative codes
(state, district, sub-district, development block, gram panchayat, village, urban local body).
Bulk download requires an interactive session on `lgdirectory.gov.in`, so this repository ships
the **importer**, not the data: point it at an export you obtained yourself and it validates,
normalises and links every row.

Expected input (CSV, one row per entity; column names are matched case-insensitively and
common LGD spellings are accepted — see ``COLUMN_ALIASES``):

    lgd_code, entity_type, name, parent_lgd_code, state_name, district_name,
    sub_district_name, version, last_updated, lat, lon

``entity_type`` must be one of state, district, sub_district, development_block,
gram_panchayat, village, urban_local_body. Development blocks and sub-districts are kept
distinct on purpose: they are different administrative concepts and LGD codes them separately.

Duplicate handling:
* a repeated ``lgd_code`` is an error unless it is byte-identical (then it is deduplicated);
* identical names under different parents are kept (real places share names);
* renamed/merged entities are resolved through ``--renames mapping.csv`` with columns
  ``old_lgd_code,new_lgd_code,reason`` so history is recorded rather than overwritten.

Usage:
    python import_lgd.py --file lgd_export.csv
    python import_lgd.py --file lgd_export.csv --renames renames.csv
    python build_admin_registry.py
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import re
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, 'data', 'atlas', 'lgd_entities.json.gz')
MANIFEST = os.path.join(ROOT, 'data', 'atlas', 'lgd_import_manifest.json')

ENTITY_TYPES = ('state', 'district', 'sub_district', 'development_block', 'gram_panchayat',
                'village', 'urban_local_body')

COLUMN_ALIASES: Dict[str, Tuple[str, ...]] = {
    'lgd_code': ('lgd_code', 'lgdcode', 'lgd code', 'code', 'entity_code', 'villagecode',
                 'village_code', 'districtcode', 'subdistrictcode', 'blockcode'),
    'entity_type': ('entity_type', 'entitytype', 'entity type', 'type', 'level',
                    'entity level'),
    'name': ('name', 'entity_name', 'entity name', 'villagename', 'village_name',
             'village name', 'districtname', 'district_name', 'district name',
             'subdistrictname', 'sub_district_name', 'sub district name', 'blockname',
             'block_name', 'block name', 'state_name', 'statename', 'state name'),
    'parent_lgd_code': ('parent_lgd_code', 'parent_code', 'parentcode'),
    'state_name': ('state_name', 'statename', 'state'),
    'district_name': ('district_name', 'districtname', 'district'),
    'sub_district_name': ('sub_district_name', 'subdistrictname', 'sub_district',
                          'subdistrict', 'tehsil', 'taluk'),
    'block_name': ('block_name', 'blockname', 'development_block', 'block'),
    'version': ('version', 'source_version', 'dataset_version'),
    'last_updated': ('last_updated', 'lastupdated', 'updated_on', 'modified_on'),
    'lat': ('lat', 'latitude'),
    'lon': ('lon', 'lng', 'longitude'),
}

TYPE_ALIASES = {
    'state': 'state', 'st': 'state',
    'district': 'district', 'dist': 'district',
    'sub_district': 'sub_district', 'sub-district': 'sub_district', 'subdistrict': 'sub_district',
    'tehsil': 'sub_district', 'taluk': 'sub_district', 'taluka': 'sub_district',
    'development_block': 'development_block', 'block': 'development_block',
    'c d block': 'development_block', 'cd block': 'development_block',
    'gram_panchayat': 'gram_panchayat', 'gp': 'gram_panchayat', 'panchayat': 'gram_panchayat',
    'village': 'village', 'revenue village': 'village',
    'urban_local_body': 'urban_local_body', 'ulb': 'urban_local_body', 'municipality':
        'urban_local_body', 'town': 'urban_local_body',
}


class LgdImportError(RuntimeError):
    """Raised when the export cannot be trusted; nothing is written in that case."""


def _canonical_columns(headers: Iterable[str]) -> Dict[str, str]:
    """Map our canonical field names to the *original* header strings of the export."""
    lowered = {re.sub(r'\s+', ' ', str(h).strip().lower()): str(h) for h in headers}
    mapping: Dict[str, str] = {}
    for target, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lowered:
                mapping[target] = lowered[alias]   # original header, not the lowered key
                break
    return mapping


def _normalise_type(value: str) -> Optional[str]:
    key = re.sub(r'[^a-z_\- ]', '', str(value or '').strip().lower())
    key = re.sub(r'\s+', ' ', key)
    return TYPE_ALIASES.get(key) or TYPE_ALIASES.get(key.replace(' ', '_'))


def _float(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def read_export(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        raise LgdImportError(f'{path} not found')
    if path.lower().endswith('.json'):
        with open(path, encoding='utf-8') as handle:
            payload = json.load(handle)
        rows = payload if isinstance(payload, list) else payload.get('entities') or []
    else:
        with open(path, encoding='utf-8-sig', newline='') as handle:
            reader = csv.DictReader(handle)
            columns = _canonical_columns(reader.fieldnames or [])
            missing = [key for key in ('lgd_code', 'entity_type', 'name') if key not in columns]
            if missing:
                raise LgdImportError(
                    f'export is missing required column(s): {", ".join(missing)}; '
                    f'headers found: {", ".join(reader.fieldnames or [])}')
            rows = []
            for raw in reader:
                rows.append({target: raw.get(source) for target, source in columns.items()})
    return rows


def apply_renames(entities: List[Dict[str, Any]], renames: Dict[str, Dict[str, str]]
                  ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Drop superseded codes but keep the rename history on the successor."""
    history: List[Dict[str, Any]] = []
    by_code = {row['lgd_code']: row for row in entities}
    removed = set()
    for old, info in renames.items():
        successor = by_code.get(info.get('new_lgd_code'))
        if successor is None:
            history.append({'old_lgd_code': old, 'status': 'successor_not_found',
                            'reason': info.get('reason')})
            continue
        successor.setdefault('also_known_as', []).append(old)
        removed.add(old)
        history.append({'old_lgd_code': old, 'new_lgd_code': info.get('new_lgd_code'),
                        'status': 'merged', 'reason': info.get('reason')})
    return [row for row in entities if row['lgd_code'] not in removed], history


def load_renames(path: Optional[str]) -> Dict[str, Dict[str, str]]:
    if not path:
        return {}
    if not os.path.exists(path):
        raise LgdImportError(f'{path} not found')
    with open(path, encoding='utf-8-sig', newline='') as handle:
        rows = list(csv.DictReader(handle))
    mapping = {}
    for row in rows:
        old = (row.get('old_lgd_code') or '').strip()
        if not old:
            continue
        mapping[old] = {'new_lgd_code': (row.get('new_lgd_code') or '').strip(),
                        'reason': (row.get('reason') or '').strip()}
    return mapping


def validate(rows: Sequence[Dict[str, Any]], source_version: Optional[str] = None
             ) -> List[Dict[str, Any]]:
    """Normalise and validate; raise rather than write a registry that cannot be trusted."""
    entities: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    problems: List[str] = []
    warnings: List[str] = []
    for index, raw in enumerate(rows, start=1):
        code = str(raw.get('lgd_code') or '').strip()
        kind = _normalise_type(raw.get('entity_type') or '')
        name = re.sub(r'\s+', ' ', str(raw.get('name') or '').strip())
        if not code:
            problems.append(f'row {index}: missing lgd_code')
            continue
        if kind is None:
            problems.append(f'row {index} ({code}): unknown entity_type '
                            f'{raw.get("entity_type")!r}')
            continue
        if not name:
            problems.append(f'row {index} ({code}): missing name')
            continue
        entry = {
            'lgd_code': code,
            'entity_type': kind,
            'name': name,
            'parent_lgd_code': str(raw.get('parent_lgd_code') or '').strip() or None,
            'state_name': re.sub(r'\s+', ' ', str(raw.get('state_name') or '').strip()) or None,
            'district_name': re.sub(r'\s+', ' ', str(raw.get('district_name') or '').strip())
            or None,
            'sub_district_name': re.sub(r'\s+', ' ', str(raw.get('sub_district_name') or '')
                                        .strip()) or None,
            'source': 'LGD',
            'source_version': str(raw.get('version') or source_version or 'unknown').strip(),
            'last_updated': str(raw.get('last_updated') or '').strip() or None,
            'lat': _float(raw.get('lat')),
            'lon': _float(raw.get('lon')),
            'geometry_available': False,
        }
        if entry['lat'] is not None and entry['lon'] is not None:
            if not (6.0 <= entry['lat'] <= 38.0 and 68.0 <= entry['lon'] <= 98.0):
                # a coordinate outside India is unusable, but the administrative record itself
                # is still valid: keep the entity, drop the coordinate, and say so
                warnings.append(f'row {index} ({code}): coordinates outside India dropped')
                entry['lat'] = entry['lon'] = None
        else:
            entry['lat'] = entry['lon'] = None
        entry['entity_id'] = (f"{kind}:{entry['lgd_code']}"
                              if kind in ('state', 'district') else
                              f"{kind}:{entry['lgd_code']}")
        if code in seen:
            if seen[code] == entry:
                continue  # byte-identical duplicate from a concatenated export
            problems.append(f'row {index}: duplicate lgd_code {code} with different content')
            continue
        seen[code] = entry
        entities.append(entry)

    if problems:
        raise LgdImportError('export failed validation:\n  ' + '\n  '.join(problems[:20]) +
                             (f'\n  ... and {len(problems) - 20} more' if len(problems) > 20 else ''))

    for message in warnings:
        print(f'warning: {message}', file=sys.stderr)
    codes = {row['lgd_code'] for row in entities}
    for row in entities:
        parent = row.get('parent_lgd_code')
        if parent and parent not in codes:
            row['parent_missing'] = True
        row['parent_entity_id'] = (f"lgd:{parent}" if parent else None)
    return entities


def write(entities: Sequence[Dict[str, Any]], manifest: Dict[str, Any], out: str = OUT,
          manifest_path: str = MANIFEST) -> Tuple[str, str]:
    os.makedirs(os.path.dirname(out), exist_ok=True)
    payload = {'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
               'entities': list(entities)}
    with gzip.open(out, 'wt', encoding='utf-8') as handle:
        json.dump(payload, handle, separators=(',', ':'))
    with open(manifest_path, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(manifest, handle, indent=2)
    return out, manifest_path


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--file', required=True, help='LGD export (.csv or .json)')
    parser.add_argument('--renames', default=None, help='CSV: old_lgd_code,new_lgd_code,reason')
    parser.add_argument('--source-version', default=None)
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        rows = read_export(args.file)
        entities = validate(rows, args.source_version)
        entities, history = apply_renames(entities, load_renames(args.renames))
    except LgdImportError as error:
        print(f'IMPORT REFUSED: {error}', file=sys.stderr)
        return 2

    by_type: Dict[str, int] = {}
    for row in entities:
        by_type[row['entity_type']] = by_type.get(row['entity_type'], 0) + 1
    manifest = {
        'imported_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'source_file': os.path.basename(args.file),
        'source_version': args.source_version or 'declared in export',
        'rows_read': len(rows),
        'entities_written': len(entities),
        'by_type': by_type,
        'duplicates_collapsed': len(rows) - len(entities),
        'renames_applied': history,
        'with_coordinates': sum(1 for row in entities if row['lat'] is not None),
        'orphan_parents': sum(1 for row in entities if row.get('parent_missing')),
        'licence_note': ('LGD data is published by the Ministry of Panchayati Raj, Government '
                         'of India. Redistribution is not bundled with this repository: keep '
                         'the export locally and cite the source.'),
    }
    out, manifest_path = write(entities, manifest, args.out)
    print(f'wrote {out} ({os.path.getsize(out) / 1e6:.2f} MB) and {manifest_path}')
    print(f'  entities {len(entities)} | by type {by_type}')
    print(f"  coordinates {manifest['with_coordinates']} | orphan parents "
          f"{manifest['orphan_parents']} | renames applied {len(history)}")
    print('next: python build_admin_registry.py')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
