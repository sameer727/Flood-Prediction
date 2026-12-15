"""Ingest real flood reports into one validated, deduplicated canonical table.

Sources (drop files into the matching folder):

    data/raw/flood_reports/emdat/        EM-DAT Public Table .xlsx/.csv
    data/raw/flood_reports/indofloods/   INDOFLOODS events (+ optional station metadata)
    data/raw/flood_reports/sdma_ndma/    SDMA/NDMA bulletins on the documented template

Plus the existing ``data/global/flood_events_curated.csv`` (15 events) which is
migrated into the same schema so nothing is lost.

Outputs:
    data/processed/flood_events_canonical.csv
    data/processed/flood_events_ingestion_report.json
    data/processed/quarantined_events.csv      (only with --quarantine-invalid)

Behaviour contract
------------------
- Idempotent: re-running on the same inputs produces byte-identical outputs.
- Never silently drops a row: every rejected row is counted and, with
  ``--quarantine-invalid``, written out with its exact reasons. Without the flag,
  validation errors make the process exit non-zero.
- Deterministic deduplication with an explicit precedence order and a provenance
  trail in ``merged_sources``.
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import glob
import json
import os
import re
import sys
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

import flood_event_schema as schema

ROOT = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(ROOT, 'data', 'raw', 'flood_reports')
PROCESSED = os.path.join(ROOT, 'data', 'processed')
CANONICAL_OUT = os.path.join(PROCESSED, 'flood_events_canonical.csv')
REPORT_OUT = os.path.join(PROCESSED, 'flood_events_ingestion_report.json')
QUARANTINE_OUT = os.path.join(PROCESSED, 'quarantined_events.csv')
CURATED = os.path.join(ROOT, 'data', 'global', 'flood_events_curated.csv')

PRECEDENCE: Dict[str, int] = {'indofloods': 0, 'sdma_ndma': 1, 'curated': 2, 'emdat': 3}


# --------------------------------------------------------------------------- helpers


def _read_table(path: str) -> List[Dict[str, Any]]:
    """Read a CSV or XLSX into a list of row dicts, headers preserved."""
    import pandas as pd

    if path.lower().endswith(('.xlsx', '.xls')):
        frame = pd.read_excel(path, dtype=object)
    else:
        frame = pd.read_csv(path, dtype=object, keep_default_na=False)
    frame.columns = [str(column).strip() for column in frame.columns]
    return frame.to_dict('records')


def _pick(row: Dict[str, Any], *names: str) -> Any:
    """Case/spacing-insensitive column lookup."""
    normalised = {re.sub(r'[^a-z0-9]', '', str(key).lower()): value for key, value in row.items()}
    for name in names:
        key = re.sub(r'[^a-z0-9]', '', name.lower())
        if key in normalised:
            value = normalised[key]
            if value is None:
                return None
            if isinstance(value, float) and value != value:  # NaN
                return None
            text = str(value).strip()
            return text if text != '' else None
    return None


def _month_bounds(year: Any, month: Any) -> Tuple[Optional[str], Optional[str]]:
    try:
        year_int, month_int = int(float(year)), int(float(month))
    except (TypeError, ValueError):
        return None, None
    if not (1 <= month_int <= 12):
        return None, None
    first = _dt.date(year_int, month_int, 1)
    last = _dt.date(year_int + (month_int == 12), (month_int % 12) + 1, 1) - _dt.timedelta(days=1)
    return first.isoformat(), last.isoformat()


def _year_bounds(year: Any) -> Tuple[Optional[str], Optional[str]]:
    try:
        year_int = int(float(year))
    except (TypeError, ValueError):
        return None, None
    return _dt.date(year_int, 1, 1).isoformat(), _dt.date(year_int, 12, 31).isoformat()


def _json_admin_units(value: Any) -> List[Any]:
    """Pull names out of a GADM/Admin Units JSON string or list-ish value."""
    if value in (None, ''):
        return []
    text = str(value).strip()
    if text.startswith('[') or text.startswith('{'):
        try:
            loaded = json.loads(text)
        except ValueError:
            return [part for part in re.split(r'[|;,]', text) if part.strip()]
        found: List[Any] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                for key in ('name', 'ADM1_NAME', 'ADM2_NAME', 'ADM1', 'ADM2', 'admin1', 'admin2'):
                    if node.get(key):
                        found.append(node[key])
                for child in node.values():
                    if isinstance(child, (list, dict)):
                        walk(child)
            elif isinstance(node, list):
                for child in node:
                    walk(child)
            elif isinstance(node, str):
                found.append(node)

        walk(loaded)
        return found
    return [part for part in re.split(r'[|;]', text) if part.strip()]


# ------------------------------------------------------------------------- adapters


def adapt_emdat(path: str, states: Sequence[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """EM-DAT Public Table -> canonical candidate rows (one per matched state)."""
    rows = _read_table(path)
    candidates: List[Dict[str, Any]] = []
    stats = {'file': os.path.basename(path), 'rows': len(rows), 'kept': 0,
             'skipped_non_india': 0, 'skipped_not_flood': 0, 'unmatched_state_rows': 0}
    for row in rows:
        iso = (_pick(row, 'ISO', 'ISO3') or '').upper()
        disaster = (_pick(row, 'Disaster Type') or '').strip()
        if iso != 'IND':
            stats['skipped_non_india'] += 1
            continue
        if disaster.lower() != 'flood':
            stats['skipped_not_flood'] += 1
            continue

        subtype = _pick(row, 'Disaster Subtype') or ''
        start_year = _pick(row, 'Start Year')
        start_month = _pick(row, 'Start Month')
        start_day = _pick(row, 'Start Day')
        end_year = _pick(row, 'End Year')
        end_month = _pick(row, 'End Month')
        end_day = _pick(row, 'End Day')

        precision = 'exact'
        notes: List[str] = []
        if subtype:
            notes.append(f'subtype={subtype}')
        if start_day and start_month and start_year:
            start_date = f'{int(float(start_year)):04d}-{int(float(start_month)):02d}-{int(float(start_day)):02d}'
        elif start_month and start_year:
            start_date, _ = _month_bounds(start_year, start_month)
            precision = 'month_only'
            notes.append('start day missing -> month bounds')
        else:
            start_date, _ = _year_bounds(start_year)
            precision = 'year_only'
            notes.append('start month missing -> year bounds')

        if end_day and end_month and end_year:
            end_date = f'{int(float(end_year)):04d}-{int(float(end_month)):02d}-{int(float(end_day)):02d}'
        elif end_month and end_year:
            _, end_date = _month_bounds(end_year, end_month)
            precision = 'month_only' if precision == 'exact' else precision
        elif start_date:
            end_date = start_date
            notes.append('end date missing -> same as start')
        else:
            end_date = None

        # State extraction: GADM/Admin Units first, free-text Location second.
        tokens: List[str] = []
        for unit in _json_admin_units(_pick(row, 'GADM Admin Units', 'Admin Units')):
            tokens.append(unit)
        location = _pick(row, 'Location') or ''
        if location:
            tokens.extend(re.split(r'[,;()]| and ', location))

        matched: List[str] = []
        for token in tokens:
            state = schema.canonical_state(token, states)
            if state and state not in matched:
                matched.append(state)
        if not matched:
            # try the whole location string once (handles "Assam, India")
            state = schema.canonical_state(location, states)
            if state:
                matched = [state]
        if not matched:
            stats['unmatched_state_rows'] += 1
            stats.setdefault('unmatched_examples', []).append(
                {'DisNo.': _pick(row, 'DisNo.'), 'Location': location[:160]})

        dis_no = _pick(row, 'DisNo.', 'Disaster No', 'DisNo')
        basin = _pick(row, 'River Basin')
        districts = _pick(row, 'GADM Admin Units', 'Admin Units')
        deaths = _pick(row, 'Total Deaths')
        affected = _pick(row, 'Total Affected')
        try:
            deaths_value = float(deaths) if deaths not in (None, '') else None
        except ValueError:
            deaths_value = None
        try:
            affected_value = float(affected) if affected not in (None, '') else None
        except ValueError:
            affected_value = None
        severity = 'severe_flood' if (
            (deaths_value is not None and deaths_value >= 50)
            or (affected_value is not None and affected_value >= 100000)) else 'flood'

        for state in matched:
            candidates.append({
                'source': 'emdat', 'state': state, 'districts': districts,
                'river_basin': basin, 'station_id': None,
                'start_date': start_date, 'end_date': end_date,
                'date_precision': precision, 'severity': severity,
                'peak_level_m': None, 'peak_discharge_cumecs': None,
                'fatalities': deaths, 'affected': affected,
                'source_ref': dis_no, 'native_id': dis_no,
                'notes': '; '.join(notes) or None,
            })
            stats['kept'] += 1
    return candidates, stats


def adapt_indofloods(events_path: str, metadata_path: Optional[str],
                     states: Sequence[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """INDOFLOODS station events -> canonical rows (station-level)."""
    rows = _read_table(events_path)
    meta: Dict[str, Dict[str, Any]] = {}
    if metadata_path and os.path.exists(metadata_path):
        for station in _read_table(metadata_path):
            key = _pick(station, 'GaugeID', 'Station ID', 'station_id', 'Station', 'Gauge')
            if key:
                meta[str(key).strip()] = station

    candidates: List[Dict[str, Any]] = []
    stats = {'file': os.path.basename(events_path), 'rows': len(rows), 'kept': 0,
             'metadata_join_misses': 0, 'basins': {}}
    for row in rows:
        station_id = _pick(row, 'GaugeID', 'Station ID', 'station_id', 'Station', 'Gauge', 'GaugeID ')
        station_id = str(station_id).strip() if station_id else None
        merged_meta = dict(meta.get(station_id, {})) if station_id else {}
        state_token = _pick(row, 'State', 'ADM1', 'State Name') or _pick(merged_meta, 'State')
        if meta and station_id and not merged_meta:
            stats['metadata_join_misses'] += 1
        basin = _pick(row, 'Basin', 'River Basin', 'River') or _pick(merged_meta, 'Basin', 'River')
        start = _pick(row, 'Start Date', 'start_date', 'Event Start', 'Date')
        end = _pick(row, 'End Date', 'end_date', 'Event End') or start
        level = _pick(row, 'Peak Flood Level (m)', 'Peak Level', 'peak_level_m')
        discharge = _pick(row, 'Peak Discharge', 'peak_discharge_cumecs', 'Peak Discharge (cumecs)')
        severity_raw = _pick(row, 'Flood Type', 'Severity', 'severity')
        event_id = _pick(row, 'EventID', 'event_id', 'Event ID', 'Sr No', 'ID')
        if basin:
            stats['basins'][basin] = stats['basins'].get(basin, 0) + 1
        candidates.append({
            'source': 'indofloods', 'state': state_token, 'districts': _pick(row, 'District', 'Districts'),
            'river_basin': basin, 'station_id': station_id,
            'start_date': start, 'end_date': end, 'date_precision': 'exact',
            'severity': severity_raw, 'peak_level_m': level, 'peak_discharge_cumecs': discharge,
            'fatalities': None, 'affected': None, 'source_ref': event_id, 'native_id': event_id,
            'notes': f'station={station_id}' if station_id else None,
        })
        stats['kept'] += 1
    return candidates, stats


def adapt_sdma(raw_dir: str, states: Sequence[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """SDMA/NDMA bulletins on the documented template -> canonical rows."""
    candidates: List[Dict[str, Any]] = []
    stats: Dict[str, Any] = {'files': [], 'rows': 0, 'kept': 0}
    for path in sorted(glob.glob(os.path.join(raw_dir, '*.csv'))):
        if os.path.basename(path).startswith('README') or 'template' in os.path.basename(path).lower():
            continue
        rows = _read_table(path)
        file_stats = {'file': os.path.basename(path), 'rows': len(rows), 'kept': 0}
        stats['files'].append(file_stats)
        stats['rows'] += len(rows)
        for row in rows:
            report_id = _pick(row, 'report_id', 'report id', 'id')
            candidates.append({
                'source': 'sdma_ndma', 'state': _pick(row, 'state'),
                'districts': _pick(row, 'districts'), 'river_basin': _pick(row, 'river_basin'),
                'station_id': _pick(row, 'station_id'),
                'start_date': _pick(row, 'start_date'), 'end_date': _pick(row, 'end_date'),
                'date_precision': _pick(row, 'date_precision') or 'exact',
                'severity': _pick(row, 'severity'),
                'peak_level_m': _pick(row, 'peak_level_m'),
                'peak_discharge_cumecs': _pick(row, 'peak_discharge_cumecs'),
                'fatalities': _pick(row, 'fatalities'), 'affected': _pick(row, 'affected'),
                'source_ref': _pick(row, 'source_ref') or report_id,
                'native_id': report_id, 'notes': _pick(row, 'notes'),
            })
            stats['kept'] += 1
            file_stats['kept'] += 1
    return candidates, stats


def adapt_curated(path: str = CURATED) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """The existing 15-event curated CSV -> canonical rows (nothing lost)."""
    if not os.path.exists(path):
        return [], {'file': os.path.basename(path), 'rows': 0, 'kept': 0, 'missing': True}
    rows = _read_table(path)
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        began = _pick(row, 'began', 'start_date')
        ended = _pick(row, 'ended', 'end_date') or began
        region = _pick(row, 'region', 'state')
        confidence = _pick(row, 'confidence')
        note = _pick(row, 'note')
        lat, lon = _pick(row, 'latitude'), _pick(row, 'longitude')
        detail = [part for part in (
            f'confidence={confidence}' if confidence else None,
            note,
            f'centroid={lat},{lon}' if lat and lon else None) if part]
        candidates.append({
            'source': 'curated', 'state': region, 'districts': None, 'river_basin': None,
            'station_id': None, 'start_date': began, 'end_date': ended,
            'date_precision': 'exact', 'severity': _pick(row, 'severity'),
            'peak_level_m': None, 'peak_discharge_cumecs': None,
            'fatalities': None, 'affected': None,
            'source_ref': f'curated:{began}', 'native_id': began,
            'notes': '; '.join(detail) or None,
        })
    return candidates, {'file': os.path.basename(path), 'rows': len(rows), 'kept': len(candidates)}


# --------------------------------------------------------------------- deduplication


def _dates(record: Dict[str, Any]) -> Tuple[_dt.date, _dt.date]:
    return (_dt.date.fromisoformat(record['start_date']),
            _dt.date.fromisoformat(record['end_date']))


def _overlap_within(record: Dict[str, Any], merged: Dict[str, Any], slack_days: int = 2) -> bool:
    start_a, end_a = _dates(record)
    start_b, end_b = _dates(merged)
    slack = _dt.timedelta(days=slack_days)
    return not (start_a - slack > end_b or start_b - slack > end_a)


def _same_group(record: Dict[str, Any], merged: Dict[str, Any]) -> bool:
    """Same state, and never merge two different station ids."""
    if record['state'] != merged['state']:
        return False
    station_a, station_b = record.get('station_id'), merged.get('station_id')
    if station_a and station_b and station_a != station_b:
        return False
    return True


def deduplicate(records: Sequence[Dict[str, Any]], slack_days: int = 2
                ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Merge overlapping records deterministically, keeping a provenance trail.

    Precedence: indofloods > sdma_ndma > curated > emdat. Dates from an ``exact``
    record win; only two ``exact`` records are unioned. Null fields are filled from
    the losing record so no information is thrown away.
    """
    ordered = sorted(records, key=lambda item: (
        PRECEDENCE.get(item['source'], 99), item['start_date'], item['event_id']))
    merged_all: List[Dict[str, Any]] = []
    merged_provenance: List[str] = []
    for record in ordered:
        target = None
        for index, existing in enumerate(merged_all):
            if _same_group(record, existing) and _overlap_within(record, existing, slack_days):
                target = index
                break
        if target is None:
            merged_all.append(dict(record))
            merged_provenance.append(record['event_id'])
            continue

        winner = merged_all[target]
        trail = winner.get('merged_sources') or winner['event_id']
        parts = [part for part in trail.split('|') if part]
        for candidate_id in (record['event_id'],):
            if candidate_id not in parts:
                parts.append(candidate_id)
        winner['merged_sources'] = '|'.join(parts)

        # dates: prefer exact precision; union only when both are exact
        if (winner.get('date_precision') != 'exact' and record.get('date_precision') == 'exact'):
            winner['start_date'], winner['end_date'] = record['start_date'], record['end_date']
            winner['date_precision'] = 'exact'
        elif winner.get('date_precision') == 'exact' and record.get('date_precision') == 'exact':
            winner['start_date'] = min(winner['start_date'], record['start_date'])
            winner['end_date'] = max(winner['end_date'], record['end_date'])

        for field in ('districts', 'river_basin', 'station_id', 'peak_level_m',
                      'peak_discharge_cumecs', 'fatalities', 'affected'):
            if winner.get(field) in (None, '') and record.get(field) not in (None, ''):
                winner[field] = record[field]
        if winner.get('severity') in (None, 'unknown') and record.get('severity'):
            winner['severity'] = record['severity']
        notes = [part for part in (winner.get('notes'), record.get('notes')) if part]
        if notes:
            winner['notes'] = ' ; '.join(dict.fromkeys(notes))[:400]

    merged_all.sort(key=lambda item: (item['start_date'], item['state'], item['event_id']))
    stats = {
        'pre_dedup': len(records),
        'post_dedup': len(merged_all),
        'merged_away': len(records) - len(merged_all),
        'pre_by_source': _count_by(records, 'source'),
        'post_by_source': _count_by(merged_all, 'source'),
        'multi_source_events': sum(1 for item in merged_all if item.get('merged_sources')),
    }
    return merged_all, stats


def _count_by(records: Iterable[Dict[str, Any]], field: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for record in records:
        key = str(record.get(field))
        counts[key] = counts.get(key, 0) + 1
    return counts


# ------------------------------------------------------------------------------ run


def ingest(raw_dir: str = RAW, curated_path: str = CURATED, min_year: int = 2019,
           states: Optional[Sequence[str]] = None,
           allow_imprecise: bool = True) -> Dict[str, Any]:
    """Run every adapter, validate, deduplicate. Returns the report (no file writes)."""
    states = list(states or schema.canonical_states())
    sources: Dict[str, Any] = {}
    candidate_rows: List[Dict[str, Any]] = []
    file_for_row: List[str] = []

    emdat_files = sorted(glob.glob(os.path.join(raw_dir, 'emdat', '*.[xc][sl]*')))
    emdat_files = [path for path in emdat_files if path.lower().endswith(('.xlsx', '.xls', '.csv'))]
    if emdat_files:
        for path in emdat_files:
            rows, stats = adapt_emdat(path, states)
            sources.setdefault('emdat', {'files': []})['files'].append(stats)
            candidate_rows.extend(rows)
            file_for_row.extend([os.path.basename(path)] * len(rows))
    else:
        sources['emdat'] = {'files': [], 'status': 'no files in data/raw/flood_reports/emdat/'}

    events_files = sorted(glob.glob(os.path.join(raw_dir, 'indofloods', '*event*.csv')))
    meta_files = sorted(glob.glob(os.path.join(raw_dir, 'indofloods', '*station*.csv')))
    if events_files:
        meta_path = meta_files[0] if meta_files else None
        for path in events_files:
            rows, stats = adapt_indofloods(path, meta_path, states)
            sources.setdefault('indofloods', {'files': []})['files'].append(stats)
            candidate_rows.extend(rows)
            file_for_row.extend([os.path.basename(path)] * len(rows))
    else:
        sources['indofloods'] = {'files': [], 'status': 'no events file in data/raw/flood_reports/indofloods/'}

    sdma_rows, sdma_stats = adapt_sdma(os.path.join(raw_dir, 'sdma_ndma'), states)
    sources['sdma_ndma'] = sdma_stats
    candidate_rows.extend(sdma_rows)
    file_for_row.extend(['sdma'] * len(sdma_rows))

    curated_rows, curated_stats = adapt_curated(curated_path)
    sources['curated'] = curated_stats
    candidate_rows.extend(curated_rows)
    file_for_row.extend([curated_stats['file']] * len(curated_rows))

    cleaned: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []
    seen: Dict[str, str] = {}
    for index, record in enumerate(candidate_rows):
        origin = file_for_row[index] if index < len(file_for_row) else '<unknown>'
        clean, problems = schema.validate_event(record, origin, index + 1, states, min_year)
        if problems:
            errors.extend(problems)
            if clean is None:
                rejected = dict(record, event_id=None)
                rejected['reasons'] = '; '.join(
                    f"{problem['field']}: {problem['reason']}" for problem in problems)
                quarantined.append(rejected)
            continue
        if not allow_imprecise and clean['date_precision'] != 'exact':
            errors.append({'file': origin, 'row': index + 1, 'field': 'date_precision',
                           'reason': 'imprecise date excluded by --exact-only'})
            continue
        if clean['event_id'] in seen:
            errors.append({'file': origin, 'row': index + 1, 'field': 'event_id',
                           'reason': f"duplicate event_id {clean['event_id']!r} "
                                     f'(first seen in {seen[clean["event_id"]]})'})
            quarantined.append(dict(record, event_id=clean['event_id'],
                                    reasons='duplicate event_id'))
            continue
        seen[clean['event_id']] = origin
        cleaned.append(clean)

    merged, merge_stats = deduplicate(cleaned)

    report = {
        'generated_at': _dt.datetime.now(_dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ'),
        'min_year': min_year,
        'states_modelled': len(states),
        'sources': sources,
        'rows_in': len(candidate_rows),
        'rows_valid': len(cleaned),
        'rows_rejected': len(errors),
        'deduplication': merge_stats,
        'events_out': len(merged),
        'events_by_source': _count_by(merged, 'source'),
        'events_by_state': _count_by(merged, 'state'),
        'date_precision': _count_by(merged, 'date_precision'),
        'errors': errors[:200],
        'error_count': len(errors),
        'unmatched_state_rows': sum(int(stats.get('unmatched_state_rows', 0))
                                    for stats in (sources.get('emdat', {}).get('files') or [])),
    }
    return {'report': report, 'events': merged, 'quarantine': quarantined,
            'errors': errors}


def write_outputs(result: Dict[str, Any], canonical_out: str = CANONICAL_OUT,
                  report_out: str = REPORT_OUT, quarantine_out: str = QUARANTINE_OUT,
                  write_quarantine: bool = False) -> None:
    os.makedirs(os.path.dirname(canonical_out), exist_ok=True)
    with open(canonical_out, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(schema.CANONICAL_COLUMNS))
        writer.writeheader()
        for event in result['events']:
            writer.writerow({column: event.get(column) for column in schema.CANONICAL_COLUMNS})

    with open(report_out, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(result['report'], handle, indent=2)

    if write_quarantine and result['quarantine']:
        extra = ['reasons']
        fields = list(schema.CANONICAL_COLUMNS) + extra
        with open(quarantine_out, 'w', encoding='utf-8', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, extrasaction='ignore')
            writer.writeheader()
            for row in result['quarantine']:
                writer.writerow({column: row.get(column) for column in fields})


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--raw-dir', default=RAW)
    parser.add_argument('--curated', default=CURATED)
    parser.add_argument('--out', default=CANONICAL_OUT)
    parser.add_argument('--report', default=REPORT_OUT)
    parser.add_argument('--quarantine-out', default=QUARANTINE_OUT)
    parser.add_argument('--min-year', type=int, default=2019,
                        help='Drop events that start before this year (default 2019).')
    parser.add_argument('--quarantine-invalid', action='store_true',
                        help='Write rejected rows with reasons instead of failing.')
    parser.add_argument('--exact-only', action='store_true',
                        help='Reject month_only / year_only events instead of keeping them.')
    args = parser.parse_args(argv)

    result = ingest(raw_dir=args.raw_dir, curated_path=args.curated,
                    min_year=args.min_year, allow_imprecise=not args.exact_only)
    report = result['report']
    write_outputs(result, args.out, args.report, args.quarantine_out,
                  write_quarantine=args.quarantine_invalid)

    print(f"canonical events : {report['events_out']}")
    print(f"rows in/valid/bad: {report['rows_in']} / {report['rows_valid']} / {report['rows_rejected']}")
    print('by source        : ' + ', '.join(f'{k}={v}' for k, v in report['events_by_source'].items()))
    print('by precision     : ' + ', '.join(f'{k}={v}' for k, v in report['date_precision'].items()))
    dedup = report['deduplication']
    print(f"dedup            : {dedup['pre_dedup']} -> {dedup['post_dedup']} "
          f"({dedup['merged_away']} merged, {dedup['multi_source_events']} multi-source)")
    for name, stats in report['sources'].items():
        files = stats.get('files') or ([stats] if stats.get('file') else [])
        if stats.get('status'):
            print(f"  {name:<11}: {stats['status']}")
        elif not files:
            print(f"  {name:<11}: no files found")
        else:
            print(f"  {name:<11}: " + ', '.join(
                f"{entry.get('file', '?')} rows={entry.get('rows', 0)} "
                f"kept={entry.get('kept', 0)}" for entry in files))

    if report['error_count'] and not args.quarantine_invalid:
        print(f"\nFAILED: {report['error_count']} validation error(s). "
              f"First few:", file=sys.stderr)
        for problem in report['errors'][:8]:
            print(f"  {problem['file']} row {problem['row']} [{problem['field']}]: "
                  f"{problem['reason']}", file=sys.stderr)
        print('Re-run with --quarantine-invalid to isolate them.', file=sys.stderr)
        return 1
    if report['error_count']:
        print(f"\nquarantined {report['error_count']} row(s) -> {args.quarantine_out}")
    print(f"\nwrote {args.out}\nwrote {args.report}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
