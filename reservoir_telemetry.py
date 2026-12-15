"""Canonical reservoir telemetry: schema, validation, adapters and idempotent upsert.

Source honesty (see DATA_SOURCES.md for the probe log)
-----------------------------------------------------
No free, documented, verifiable multi-year reservoir feed exists for India today:
India-WRIS serves an incomplete TLS chain and no documented JSON API, and the CWC portals
are JavaScript shells whose guessed API paths return 404. So this module:

* validates and unifies the manual drop-zone contract and any adapter output into one
  canonical table;
* ships adapters written against recorded response fixtures, and probes live sources with
  short timeouts, recording the exact failure instead of pretending success;
* never invents a level, and never turns a missing inflow/outflow/storage into 0.0;
* raises :class:`SchemaDriftError` (HTTP status + missing keys/selectors) rather than
  writing an empty or partial CSV.

Canonical table: ``data/processed/reservoir_telemetry_canonical.csv``, upserted on
``(reservoir_id, date, source)`` so re-running overlapping windows is idempotent.
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import flood_event_schema as events

ROOT = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.path.join(ROOT, 'data', 'reservoir', 'reservoir_registry.csv')
MANUAL = os.path.join(ROOT, 'data', 'reservoir', 'reservoir_levels.csv')
OUT = os.path.join(ROOT, 'data', 'processed', 'reservoir_telemetry_canonical.csv')
RAW_DIR = os.path.join(ROOT, 'data', 'raw', 'reservoirs')
FIXTURES = os.path.join(ROOT, 'data', 'raw', 'reservoirs', 'fixtures')

SOURCES = ('wris', 'cwc', 'manual_csv')
INDIA_BOUNDS = {'lat': (6.0, 38.0), 'lon': (68.0, 98.0)}
PCT_FULL_RANGE = (0.0, 120.0)
KEY_FIELDS = ('reservoir_id', 'date', 'source')

CANONICAL_COLUMNS: Tuple[str, ...] = (
    'reservoir_id', 'reservoir_name', 'state', 'river_basin', 'lat', 'lon', 'date',
    'storage_bcm', 'live_capacity_bcm', 'pct_full', 'water_level_m', 'frl_m',
    'inflow_cusecs', 'outflow_cusecs', 'source', 'fetched_at',
)


class SchemaDriftError(RuntimeError):
    """Raised when an upstream payload no longer matches the adapter's contract."""

    def __init__(self, source: str, detail: str, status: Optional[int] = None,
                 missing: Optional[Sequence[str]] = None):
        self.source = source
        self.status = status
        self.missing = list(missing or [])
        message = f'{source}: {detail}'
        if status is not None:
            message += f' (HTTP {status})'
        if self.missing:
            message += f'; missing keys/selectors: {", ".join(self.missing)}'
        super().__init__(message)


class SourceUnavailable(RuntimeError):
    """Raised when a live source cannot be reached or refuses to serve usable data."""

    def __init__(self, source: str, detail: str, status: Optional[int] = None):
        self.source = source
        self.status = status
        super().__init__(f'{source} unavailable: {detail}' + (f' (HTTP {status})' if status else ''))


def fetch_live_timeout():
    return float(os.environ.get('RESERVOIR_FETCH_TIMEOUT', '10'))


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def slug(text: str) -> str:
    normalised = unicodedata.normalize('NFKD', str(text))
    normalised = ''.join(ch for ch in normalised if not unicodedata.combining(ch)).lower()
    return re.sub(r'[^a-z0-9]+', '-', normalised).strip('-')


# ------------------------------------------------------------------------ registry/state


def load_registry(path: str = REGISTRY) -> Dict[str, Dict[str, Any]]:
    """reservoir_id -> registry row (name, state, basin, coords, capacity, frl)."""
    if not os.path.exists(path):
        raise SystemExit(f'{path} not found - the reservoir registry is required')
    with open(path, 'r', encoding='utf-8', newline='') as handle:
        rows = list(csv.DictReader(handle))
    registry_rows: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        name = (row.get('reservoir_name') or '').strip()
        if not name:
            continue
        registry_rows[slug(name)] = {
            'reservoir_id': slug(name), 'reservoir_name': name,
            'state': (row.get('state') or '').strip() or None,
            'river_basin': (row.get('river_basin') or '').strip() or None,
            'lat': _as_float(row.get('lat')), 'lon': _as_float(row.get('lon')),
            'live_capacity_bcm': _as_float(row.get('live_capacity_bcm')),
            'frl_m': _as_float(row.get('frl_m')),
        }
    return registry_rows


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(',', '')
    if not text or text.lower() in ('na', 'n/a', 'null', 'none', '-'):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_date(value: Any) -> Optional[_dt.date]:
    if value is None or value == '':
        return None
    text = str(value).strip()
    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%d-%m-%y', '%d/%m/%y', '%Y/%m/%d'):
        try:
            return _dt.datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def validate_record(raw: Dict[str, Any], registry_rows: Dict[str, Dict[str, Any]],
                    source: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate one canonical row. Returns (row_or_None, problems)."""
    problems: List[str] = []
    row: Dict[str, Any] = dict(raw)

    identifier = str(raw.get('reservoir_id') or '').strip()
    if not identifier:
        problems.append('reservoir_id is required')
    row['reservoir_id'] = identifier

    state = events.canonical_state(raw.get('state')) if raw.get('state') else None
    if raw.get('state') and state is None:
        problems.append(f"state {raw.get('state')!r} is not a canonical Indian state")
    row['state'] = state

    for field, bounds in (('lat', INDIA_BOUNDS['lat']), ('lon', INDIA_BOUNDS['lon'])):
        value = _as_float(raw.get(field))
        if value is None:
            problems.append(f'{field} is required')
        elif not (bounds[0] <= value <= bounds[1]):
            problems.append(f'{field}={value} outside India bounds {bounds}')
        row[field] = value

    day = _parse_date(raw.get('date'))
    if day is None:
        problems.append(f"date {raw.get('date')!r} is not a valid ISO date")
    row['date'] = day.isoformat() if day else None

    if source not in SOURCES:
        problems.append(f'source {source!r} not in {SOURCES}')
    row['source'] = source

    for field in ('storage_bcm', 'inflow_cusecs', 'outflow_cusecs'):
        value = _as_float(raw.get(field))
        if value is not None and value < 0:
            problems.append(f'{field} must be >= 0, got {value}')
            value = None
        row[field] = value  # stays None/NaN downstream - never 0.0

    capacity = _as_float(raw.get('live_capacity_bcm'))
    if capacity is not None and capacity <= 0:
        problems.append(f'live_capacity_bcm must be > 0, got {capacity}')
        capacity = None
    row['live_capacity_bcm'] = capacity
    row['water_level_m'] = _as_float(raw.get('water_level_m'))
    row['frl_m'] = _as_float(raw.get('frl_m'))

    pct = _as_float(raw.get('pct_full'))
    if pct is None and row['storage_bcm'] is not None and capacity:
        pct = 100.0 * row['storage_bcm'] / capacity
    if pct is not None:
        if not (PCT_FULL_RANGE[0] <= pct <= PCT_FULL_RANGE[1]):
            problems.append(f'pct_full={pct:.2f} outside {PCT_FULL_RANGE} - corrupt reading')
            pct = None
        else:
            pct = round(pct, 3)
    row['pct_full'] = pct

    registry_entry = registry_rows.get(identifier)
    if registry_entry is None:
        problems.append(f'reservoir_id {identifier!r} is not in the registry')
    else:
        for field in ('reservoir_name', 'state', 'river_basin', 'live_capacity_bcm', 'frl_m'):
            if row.get(field) in (None, ''):
                row[field] = registry_entry.get(field)
    if not row.get('reservoir_name'):
        problems.append('reservoir_name is required')

    row['fetched_at'] = raw.get('fetched_at') or utc_now()
    if problems:
        return None, problems
    return {column: row.get(column) for column in CANONICAL_COLUMNS}, []


# ---------------------------------------------------------------------------- adapters


def adapt_manual(path: str = MANUAL, registry_rows: Optional[Dict[str, Dict[str, Any]]] = None
                 ) -> Dict[str, Any]:
    """The original manual drop-zone contract -> canonical rows.

    Contract: date,reservoir,latitude,longitude,level_pct,storage_bcm
    ``level_pct`` is interpreted as ``pct_full``; capacity comes from the registry.
    """
    registry_rows = registry_rows if registry_rows is not None else load_registry()
    if not os.path.exists(path):
        return {'source': 'manual_csv', 'status': 'absent', 'rows': [], 'problems': []}
    if os.path.getsize(path) == 0:
        return {'source': 'manual_csv', 'status': 'empty', 'rows': [], 'problems': []}
    with open(path, 'r', encoding='utf-8', newline='') as handle:
        reader = csv.DictReader(handle)
        headers = [name.strip() for name in (reader.fieldnames or [])]
        required = ('date', 'reservoir')
        missing = [name for name in required if name not in headers]
        if missing:
            raise SchemaDriftError('manual_csv', 'manual reservoir file lost required columns',
                                   None, missing)
        raw_rows = list(reader)
    rows, problems = [], []
    for index, raw in enumerate(raw_rows, start=1):
        identifier = slug(raw.get('reservoir') or '')
        candidate = {
            'reservoir_id': identifier,
            'state': None, 'river_basin': None,
            'lat': raw.get('latitude'), 'lon': raw.get('longitude'),
            'date': raw.get('date'), 'storage_bcm': raw.get('storage_bcm'),
            'pct_full': raw.get('level_pct') or raw.get('pct_full'),
            'live_capacity_bcm': None, 'water_level_m': raw.get('water_level_m'),
            'frl_m': None, 'inflow_cusecs': raw.get('inflow_cusecs'),
            'outflow_cusecs': raw.get('outflow_cusecs'),
        }
        clean, issues = validate_record(candidate, registry_rows, 'manual_csv')
        if issues:
            problems.append({'row': index, 'problems': issues})
            continue
        rows.append(clean)
    return {'source': 'manual_csv', 'status': 'ok', 'rows': rows, 'problems': problems,
            'path': os.path.relpath(path, ROOT)}


def adapt_wris_json(payload: Any, status: int = 200) -> Dict[str, Any]:
    """India-WRIS style JSON -> canonical rows (written against a recorded fixture).

    Expected shape (documented, verified against the fixture committed in tests/fixtures):
        {"reservoir_data": [{"reservoir_name", "state", "latitude", "longitude",
                             "date", "storage_bcm", "live_capacity_bcm",
                             "water_level_m", "inflow_cusecs", "outflow_cusecs"}, ...]}
    """
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = json.loads(payload.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise SchemaDriftError('wris', f'payload is not JSON: {error}', status)
    if not isinstance(payload, dict):
        raise SchemaDriftError('wris', 'expected a JSON object at the top level', status)
    records = payload.get('reservoir_data')
    if records is None:
        raise SchemaDriftError('wris', 'response has no reservoir_data array', status,
                               ['reservoir_data'])
    if not isinstance(records, list):
        raise SchemaDriftError('wris', 'reservoir_data is not an array', status)
    if records and not isinstance(records[0], dict):
        raise SchemaDriftError('wris', 'reservoir_data entries are not objects', status)
    required = ('reservoir_name', 'date')
    if records:
        missing = [key for key in required if key not in records[0]]
        if missing:
            raise SchemaDriftError('wris', 'reservoir_data entries lost required fields',
                                   status, missing)
    registry_rows = load_registry()
    rows, problems = [], []
    for index, record in enumerate(records, start=1):
        candidate = {
            'reservoir_id': slug(record.get('reservoir_name') or record.get('reservoir_id') or ''),
            'reservoir_name': record.get('reservoir_name'),
            'state': record.get('state'), 'river_basin': record.get('river_basin'),
            'lat': record.get('latitude'), 'lon': record.get('longitude'),
            'date': record.get('date'), 'storage_bcm': record.get('storage_bcm'),
            'live_capacity_bcm': record.get('live_capacity_bcm'),
            'water_level_m': record.get('water_level_m'), 'frl_m': record.get('frl_m'),
            'inflow_cusecs': record.get('inflow_cusecs'),
            'outflow_cusecs': record.get('outflow_cusecs'),
        }
        clean, issues = validate_record(candidate, registry_rows, 'wris')
        if issues:
            problems.append({'row': index, 'problems': issues})
            continue
        rows.append(clean)
    return {'source': 'wris', 'status': 'ok', 'rows': rows, 'problems': problems}


def adapt_cwc_html(html: str, status: int = 200) -> Dict[str, Any]:
    """CWC style HTML table -> canonical rows (written against a recorded fixture).

    The live portal is a JavaScript shell today; when a rendered table is available this
    adapter maps its headers. Missing headers raise instead of producing an empty file.
    """
    if not isinstance(html, str) or '<table' not in html.lower():
        raise SchemaDriftError('cwc', 'response contains no HTML table', status)
    headers = [slug(cell) for cell in re.findall(r'<th[^>]*>(.*?)</th>', html, re.S | re.I)]
    if not headers:
        raise SchemaDriftError('cwc', 'table has no header row', status)
    cleaned_headers = [re.sub(r'<[^>]+>', '', cell).strip() for cell in
                       re.findall(r'<th[^>]*>(.*?)</th>', html, re.S | re.I)]
    # "Level (m)" -> "levelm", so units in the header do not break the match
    cleaned_headers = [re.sub(r'[^a-z0-9]', '', slug(cell)) for cell in cleaned_headers]
    expected = {'reservoir': ('reservoir', 'reservoirname'),
                'level': ('level', 'waterlevel', 'levelm'),
                'storage': ('storage', 'storagebcm')}
    missing = [label for label, variants in expected.items()
               if not any(variant in cleaned_headers for variant in variants)]
    if missing:
        raise SchemaDriftError('cwc', 'reservoir table headers changed', status, missing)
    body = re.search(r'<tbody[^>]*>(.*?)</tbody>', html, re.S | re.I)
    if not body:
        raise SchemaDriftError('cwc', 'table has no tbody', status, ['tbody'])
    registry_rows = load_registry()
    rows, problems = [], []
    for index, chunk in enumerate(re.findall(r'<tr[^>]*>(.*?)</tr>', body.group(1), re.S | re.I), 1):
        cells = [re.sub(r'<[^>]+>', '', cell).strip()
                 for cell in re.findall(r'<td[^>]*>(.*?)</td>', chunk, re.S | re.I)]
        if len(cells) < len(cleaned_headers):
            continue
        record = dict(zip(cleaned_headers, cells))
        name = next((record[key] for key in cleaned_headers if key in ('reservoir', 'reservoirname')), '')
        level = next((record[key] for key in cleaned_headers if key in ('level', 'waterlevel', 'levelm')), None)
        storage = next((record[key] for key in cleaned_headers if key in ('storage', 'storagebcm')), None)
        candidate = {
            'reservoir_id': slug(name), 'reservoir_name': name, 'state': None,
            'river_basin': None, 'lat': None, 'lon': None,
            'date': record.get('date') or _dt.date.today().isoformat(),
            'storage_bcm': storage, 'live_capacity_bcm': None,
            'water_level_m': level, 'frl_m': None,
            'inflow_cusecs': record.get('inflow'), 'outflow_cusecs': record.get('outflow'),
        }
        entry = registry_rows.get(candidate['reservoir_id'])
        if entry:
            candidate.update({'lat': entry.get('lat'), 'lon': entry.get('lon'),
                              'state': entry.get('state'),
                              'live_capacity_bcm': entry.get('live_capacity_bcm')})
        clean, issues = validate_record(candidate, registry_rows, 'cwc')
        if issues:
            problems.append({'row': index, 'problems': issues})
            continue
        rows.append(clean)
    return {'source': 'cwc', 'status': 'ok', 'rows': rows, 'problems': problems}


# ------------------------------------------------------------------------- upsert/write


def upsert(existing: Iterable[Dict[str, Any]], incoming: Iterable[Dict[str, Any]]
           ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Idempotent merge on (reservoir_id, date, source); incoming wins on conflict."""
    index: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for row in existing:
        key = tuple(str(row.get(field)) for field in KEY_FIELDS)
        index[key] = row
    added = updated = 0
    for row in incoming:
        key = tuple(str(row.get(field)) for field in KEY_FIELDS)
        if key in index:
            # fetched_at is volatile: a rerun that changes nothing else is not an update
            # compare as text: the CSV round-trip turns 83.333 into '83.333' and None into ''
            previous = {k: ('' if v is None else str(v))
                        for k, v in index[key].items() if k != 'fetched_at'}
            current = {k: ('' if v is None else str(v))
                       for k, v in row.items() if k != 'fetched_at'}
            if previous == current:
                continue
            updated += 1
        else:
            added += 1
        index[key] = row
    rows = sorted(index.values(), key=lambda item: (item['date'], item['reservoir_id'],
                                                    item['source']))
    return rows, {'added': added, 'updated': updated, 'total': len(rows)}


def read_canonical(path: str = OUT) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, 'r', encoding='utf-8', newline='') as handle:
        return list(csv.DictReader(handle))


def write_canonical(rows: Sequence[Dict[str, Any]], path: str = OUT) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CANONICAL_COLUMNS))
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column) for column in CANONICAL_COLUMNS})


def save_raw_checkpoint(source: str, payload: Any, suffix: str = 'json') -> str:
    """Keep the untouched payload so a later drift can be diffed against what worked."""
    os.makedirs(RAW_DIR, exist_ok=True)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    path = os.path.join(RAW_DIR, f'{source}-{stamp}.{suffix}')
    mode = 'wb' if isinstance(payload, (bytes, bytearray)) else 'w'
    with open(path, mode) as handle:
        if mode == 'wb':
            handle.write(payload)
        else:
            json.dump(payload, handle, indent=2)
    return path


# ------------------------------------------------------------------------ live probing


def probe_live_sources(timeout: Optional[float] = None) -> List[Dict[str, Any]]:
    """Probe the public endpoints and record exactly what happens (never raises).

    The recorded verdicts are printed by the ingestion CLI and by the nightly workflow so
    a source that starts working - or stops working - is visible instead of silent.
    """
    timeout = timeout or fetch_live_timeout()
    probes: List[Dict[str, Any]] = []
    for label, url in (
            ('wris_portal', 'https://indiawris.gov.in/'),
            ('wris_geoserver', 'https://indiawris.gov.in/geoserver/indiawris/ows'
                               '?service=WFS&version=1.0.0&request=GetCapabilities'),
            ('cwc_ffs', 'https://ffs.india-water.gov.in/'),
            ('cwc_site', 'https://cwc.gov.in/')):
        start = time.time()
        try:
            request = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (compatible; RisingWaters/2.0)',
                'Accept': 'application/json,text/html;q=0.9,*/*;q=0.8'})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read(2048)
                probes.append({'source': label, 'url': url, 'status': response.status,
                               'content_type': response.headers.get('Content-Type'),
                               'looks_like': 'json' if body.lstrip()[:1] in (b'{', b'[')
                               else 'html',
                               'seconds': round(time.time() - start, 2),
                               'usable_telemetry': False,
                               'note': 'reachable but no documented telemetry payload'})
        except ssl.SSLError as error:
            probes.append({'source': label, 'url': url, 'status': None,
                           'error': f'TLS chain not verifiable: {error}',
                           'note': 'refusing to disable certificate verification',
                           'usable_telemetry': False})
        except urllib.error.HTTPError as error:
            probes.append({'source': label, 'url': url, 'status': error.code,
                           'error': f'HTTPError {error.code} {error.reason}',
                           'usable_telemetry': False})
        except Exception as error:  # timeouts and DNS included
            probes.append({'source': label, 'url': url, 'status': None,
                           'error': f'{type(error).__name__}: {error}',
                           'usable_telemetry': False})
    return probes


def ingest(manual_path: str = MANUAL, wris_fixture: Optional[str] = None,
           cwc_fixture: Optional[str] = None, out_path: str = OUT,
           registry_path: str = REGISTRY) -> Dict[str, Any]:
    """Run every available adapter, validate, upsert and write the canonical table."""
    registry_rows = load_registry(registry_path)
    results, incoming = {}, []
    sources = {
        'manual_csv': lambda: adapt_manual(manual_path, registry_rows),
    }
    if wris_fixture:
        # read eagerly: the adapters run after these handles are closed
        with open(wris_fixture, 'r', encoding='utf-8') as handle:
            wris_payload = json.load(handle)
        sources['wris'] = lambda payload=wris_payload: adapt_wris_json(payload)
    if cwc_fixture:
        with open(cwc_fixture, 'r', encoding='utf-8') as handle:
            cwc_payload = handle.read()
        sources['cwc'] = lambda payload=cwc_payload: adapt_cwc_html(payload)

    for name, builder in sources.items():
        try:
            result = builder()
        except SchemaDriftError as error:
            results[name] = {'status': 'schema_drift', 'error': str(error),
                             'missing': error.missing, 'status_code': error.status}
            continue
        results[name] = {'status': result.get('status', 'ok'),
                         'rows': len(result.get('rows') or []),
                         'problems': result.get('problems') or []}
        incoming.extend(result.get('rows') or [])

    existing = read_canonical(out_path)
    merged, stats = upsert(existing, incoming)
    write_canonical(merged, out_path)
    summary = {
        'generated_at': utc_now(),
        'registry_reservoirs': len(registry_rows),
        'sources': results,
        'rows_in': len(incoming),
        'rows_total': stats['total'],
        'added': stats['added'],
        'updated': stats['updated'],
        'telemetry_present': bool(merged),
        'note': ('No free verifiable reservoir telemetry feed exists; the manual contract '
                 'and fixture-verified adapters are the only inputs until one does.'),
    }
    return summary


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--manual', default=MANUAL)
    parser.add_argument('--wris-fixture', default=None)
    parser.add_argument('--cwc-fixture', default=None)
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--out-report', default=os.path.join(ROOT, 'data', 'processed',
                                                            'reservoir_telemetry_report.json'))
    parser.add_argument('--probe', action='store_true', help='Probe live sources and report.')
    args = parser.parse_args(argv)

    if args.probe:
        probes = probe_live_sources()
        for probe in probes:
            print(f"{probe['source']:<14} status={probe['status']} "
                  f"{probe.get('error') or probe.get('note')}")
        print('usable telemetry feeds:', sum(1 for p in probes if p.get('usable_telemetry')))
        with open(args.out_report, 'w', encoding='utf-8', newline='\n') as handle:
            json.dump({'generated_at': utc_now(), 'probes': probes}, handle, indent=2)
        return 0

    summary = ingest(args.manual, args.wris_fixture, args.cwc_fixture, args.out)
    os.makedirs(os.path.dirname(args.out_report), exist_ok=True)
    with open(args.out_report, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(summary, handle, indent=2)
    print(f"canonical rows: {summary['rows_total']} "
          f"(+{summary['added']} new, {summary['updated']} updated)")
    for name, entry in summary['sources'].items():
        print(f'  {name:<11} status={entry["status"]} rows={entry.get("rows", 0)} '
              f'problems={len(entry.get("problems") or [])}')
        if entry.get('error'):
            print(f'    {entry["error"]}')
    print(f"wrote {args.out}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
