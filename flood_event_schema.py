"""Strict schema, state normalisation and deterministic IDs for real flood events.

Every row that reaches ``data/processed/flood_events_canonical.csv`` passes through
:func:`validate_event`. Nothing is coerced silently: a bad row produces structured
errors ``{file, row, field, reason}`` and the caller decides whether to quarantine it
or fail. Corpus-level checks (duplicate ids, overlapping events) live in the ingestion
module, because they need to see the whole batch.

Design notes
------------
- The canonical state list is read from ``state_profiles.json`` so this module can
  never drift from the states the model actually serves.
- Aliases are an explicit dictionary, not fuzzy matching: a misspelling either maps
  for a documented reason or is surfaced as unmapped.
- ``date_precision`` exists because EM-DAT frequently knows only the month. Those
  rows must not become fake daily labels; daily scoring excludes them by default.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')

SOURCES: Tuple[str, ...] = ('emdat', 'indofloods', 'sdma_ndma', 'curated')
SEVERITIES: Tuple[str, ...] = ('watch', 'flood', 'severe_flood', 'unknown')
DATE_PRECISIONS: Tuple[str, ...] = ('exact', 'month_only', 'year_only')
EARLIEST_DATE = '2015-01-01'

#: Column order of the canonical CSV. ``notes`` is additive: it preserves source
#: detail (EM-DAT subtype, curated confidence) that the strict schema has no field for.
CANONICAL_COLUMNS: Tuple[str, ...] = (
    'event_id', 'source', 'state', 'districts', 'river_basin', 'station_id',
    'start_date', 'end_date', 'date_precision', 'severity', 'peak_level_m',
    'peak_discharge_cumecs', 'fatalities', 'affected', 'source_ref',
    'merged_sources', 'notes',
)

NUMERIC_FIELDS: Tuple[str, ...] = ('peak_level_m', 'peak_discharge_cumecs')
INTEGER_FIELDS: Tuple[str, ...] = ('fatalities', 'affected')

#: Historical and variant spellings that must resolve to a modelled state.
STATE_ALIASES: Dict[str, str] = {
    'orissa': 'Odisha',
    'odissa': 'Odisha',
    'odhisa': 'Odisha',
    'uttaranchal': 'Uttarakhand',
    'uttarakhand': 'Uttarakhand',
    'pondicherry': 'Puducherry',
    'puducherry': 'Puducherry',
    'jammu & kashmir': 'Jammu & Kashmir',
    'jammu and kashmir': 'Jammu & Kashmir',
    'jammu kashmir': 'Jammu & Kashmir',
    'j&k': 'Jammu & Kashmir',
    'j and k': 'Jammu & Kashmir',
    'jk': 'Jammu & Kashmir',
    'telengana': 'Telangana',
    'telangana': 'Telangana',
    'chatisgarh': 'Chhattisgarh',
    'chattisgarh': 'Chhattisgarh',
    'chhatisgarh': 'Chhattisgarh',
    'tamilnadu': 'Tamil Nadu',
    'tamil nadu': 'Tamil Nadu',
    'tamilnad': 'Tamil Nadu',
    'nct of delhi': 'Delhi',
    'new delhi': 'Delhi',
    'delhi ncr': 'Delhi',
    'ncr': 'Delhi',
    'bengal': 'West Bengal',
    'west bengal': 'West Bengal',
    'kerela': 'Kerala',
    'keralam': 'Kerala',
    'maharastra': 'Maharashtra',
    'maharasthra': 'Maharashtra',
    'rajastan': 'Rajasthan',
    'rajasthan': 'Rajasthan',
    'gujrat': 'Gujarat',
    'harayana': 'Haryana',
    'karnatka': 'Karnataka',
    'karnataka': 'Karnataka',
    'andhra': 'Andhra Pradesh',
    'andhra pradesh': 'Andhra Pradesh',
    'arunachal': 'Arunachal Pradesh',
    'arunachal pradesh': 'Arunachal Pradesh',
    'himachal': 'Himachal Pradesh',
    'himachal pradesh': 'Himachal Pradesh',
    'madhya pradesh': 'Madhya Pradesh',
    'mp': None,  # too ambiguous to map; surfaced as unmapped on purpose
    'uttar pradesh': 'Uttar Pradesh',
    'up': None,
    'assam': 'Assam',
    'bihar': 'Bihar',
    'goa': 'Goa',
    'gujarat': 'Gujarat',
    'haryana': 'Haryana',
    'jharkhand': 'Jharkhand',
    'manipur': 'Manipur',
    'meghalaya': 'Meghalaya',
    'mizoram': 'Mizoram',
    'nagaland': 'Nagaland',
    'punjab': 'Punjab',
    'sikkim': 'Sikkim',
    'tripura': 'Tripura',
}

#: States/UTs that exist in reality but are not modelled. Reported separately so a
#: journal is visible rather than pretending the event never happened.
NOT_MODELLED = ('Puducherry', 'Chandigarh', 'Ladakh', 'Andaman & Nicobar Islands',
                'Dadra & Nagar Haveli and Daman & Diu', 'Lakshadweep')

_ISO_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def canonical_states(path: Optional[str] = None) -> List[str]:
    """State names exactly as the model serves them."""
    with open(path or STATE_PROFILES, 'r', encoding='utf-8') as handle:
        payload = json.load(handle)
    return sorted((payload.get('profiles') or {}).keys())


def state_reference_stations(path: Optional[str] = None) -> Dict[str, str]:
    """state -> reference gauge name, from the same file."""
    with open(path or STATE_PROFILES, 'r', encoding='utf-8') as handle:
        payload = json.load(handle)
    references = payload.get('references') or {}
    return {state: values['station'] for state, values in references.items()
            if isinstance(values, dict) and values.get('station')}


def _fold(text: str) -> str:
    """Lowercase, strip accents, collapse whitespace and punctuation for matching."""
    normalised = unicodedata.normalize('NFKD', str(text))
    normalised = ''.join(ch for ch in normalised if not unicodedata.combining(ch))
    normalised = normalised.lower().replace('&', ' and ')
    normalised = re.sub(r'[^a-z0-9 ]+', ' ', normalised)
    return re.sub(r'\s+', ' ', normalised).strip()


def canonical_state(token: Any, states: Optional[Sequence[str]] = None) -> Optional[str]:
    """Resolve one state token to its canonical name, or None if it cannot be."""
    if token is None:
        return None
    text = str(token).strip()
    if not text:
        return None
    states = list(states or canonical_states())
    for state in states:  # exact match first
        if text == state:
            return state
    folded = _fold(text)
    for state in states:  # folded exact match
        if _fold(state) == folded:
            return state
    if folded in STATE_ALIASES:
        return STATE_ALIASES[folded]
    # strip common suffixes such as "state" / "district of"
    for suffix in (' state', ' district', ' region'):
        if folded.endswith(suffix):
            return canonical_state(folded[:-len(suffix)], states)
    return None


def state_slug(state: str) -> str:
    """Stable slug used inside event ids."""
    return _fold(state).replace(' and ', '-').replace(' ', '-')


def make_event_id(source: str, native_id: Any, state: str) -> str:
    """Deterministic id: ``{source}:{native_id}:{state_slug}``."""
    native = str(native_id).strip().replace(' ', '_')
    return f'{source}:{native}:{state_slug(state)}'


def normalize_districts(value: Any) -> Optional[str]:
    """Pipe-separated, title-cased district list, or None."""
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        parts = [str(item) for item in value]
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.startswith('['):  # GADM JSON-ish list
            try:
                loaded = json.loads(text)
                parts = [str(item) for item in loaded] if isinstance(loaded, list) else [text]
            except (ValueError, TypeError):
                parts = re.split(r'[|;,]', text)
        else:
            parts = re.split(r'[|;,]', text)
    cleaned = []
    for part in parts:
        name = re.sub(r'\s+', ' ', str(part)).strip()
        if not name:
            continue
        name = ' '.join(word.capitalize() if (word.islower() or word.isupper()) else word
                         for word in name.split())
        if name not in cleaned:
            cleaned.append(name)
    return '|'.join(cleaned) if cleaned else None


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(',', '')
    if not text:
        return None
    return float(text)


def _as_int(value: Any) -> Optional[int]:
    number = _as_float(value)
    return None if number is None else int(round(number))


def _parse_date(value: Any) -> Optional[_dt.date]:
    if value is None or value == '':
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d', '%Y-%m-%d %H:%M:%S'):
        try:
            return _dt.datetime.strptime(text[:len(fmt) + 2], fmt).date()
        except ValueError:
            continue
    try:  # last resort: pandas handles most other spellings
        import pandas as pd
        return pd.to_datetime(text, errors='raise').date()
    except Exception:
        return None


def _error(source_file: str, row: int, field: str, reason: str) -> Dict[str, Any]:
    return {'file': source_file, 'row': row, 'field': field, 'reason': reason}


def validate_event(raw: Dict[str, Any], source_file: str = '<memory>',
                   row: int = 0, states: Optional[Sequence[str]] = None,
                   min_year: int = 2015) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Validate one candidate record.

    Returns ``(clean_record_or_None, errors)``. A record is only clean when every
    mandatory rule holds; errors explain each failure precisely enough to fix the
    source row without re-running with print debugging.
    """
    states = list(states or canonical_states())
    errors: List[Dict[str, Any]] = []
    clean: Dict[str, Any] = {}

    source = str(raw.get('source') or '').strip()
    if source not in SOURCES:
        errors.append(_error(source_file, row, 'source', f'unknown source {source!r}'))
    clean['source'] = source

    state_token = raw.get('state')
    state = canonical_state(state_token, states)
    if state is None:
        hint = ''
        if canonical_state(state_token, list(NOT_MODELLED)) or str(state_token or '').strip() in NOT_MODELLED:
            hint = ' (state exists but is not modelled - add its profile first)'
        errors.append(_error(source_file, row, 'state',
                             f'cannot map state {state_token!r} to a canonical state{hint}'))
    elif state not in states:
        errors.append(_error(source_file, row, 'state',
                             f'state {state!r} is not modelled by any state profile'))
    else:
        clean['state'] = state

    start = _parse_date(raw.get('start_date'))
    end = _parse_date(raw.get('end_date'))
    if start is None:
        errors.append(_error(source_file, row, 'start_date',
                             f'unparseable start_date {raw.get("start_date")!r}'))
    if end is None:
        if start is not None and raw.get('end_date') in (None, ''):
            end = start  # open-ended event: same-day, flagged in notes by the adapter
        else:
            errors.append(_error(source_file, row, 'end_date',
                                 f'unparseable end_date {raw.get("end_date")!r}'))
    if start and end:
        if start > end:
            errors.append(_error(source_file, row, 'end_date',
                                 f'end_date {end} is before start_date {start}'))
        if start < _dt.date.fromisoformat(EARLIEST_DATE):
            errors.append(_error(source_file, row, 'start_date',
                                 f'start_date {start} predates {EARLIEST_DATE}'))
        if start.year < min_year:
            errors.append(_error(source_file, row, 'start_date',
                                 f'start_date {start} is before --min-year {min_year}'))
        clean['start_date'] = start.isoformat()
        clean['end_date'] = end.isoformat()

    precision = str(raw.get('date_precision') or 'exact').strip().lower()
    if precision not in DATE_PRECISIONS:
        errors.append(_error(source_file, row, 'date_precision',
                             f'date_precision {precision!r} not in {DATE_PRECISIONS}'))
    clean['date_precision'] = precision

    severity = str(raw.get('severity') or 'unknown').strip().lower().replace(' ', '_')
    severity = {'high': 'severe_flood', 'medium': 'flood', 'low': 'watch',
                'severe': 'severe_flood', 'riverine_flood': 'flood',
                'flash_flood': 'flood', '': 'unknown'}.get(severity, severity)
    if severity not in SEVERITIES:
        errors.append(_error(source_file, row, 'severity',
                             f'severity {severity!r} not in {SEVERITIES}'))
    clean['severity'] = severity

    for field in NUMERIC_FIELDS:
        try:
            value = _as_float(raw.get(field))
        except (TypeError, ValueError):
            errors.append(_error(source_file, row, field, f'not a number: {raw.get(field)!r}'))
            value = None
        if value is not None and value < 0:
            errors.append(_error(source_file, row, field, f'must be >= 0, got {value}'))
            value = None
        clean[field] = value

    for field in INTEGER_FIELDS:
        try:
            value = _as_int(raw.get(field))
        except (TypeError, ValueError):
            errors.append(_error(source_file, row, field, f'not an integer: {raw.get(field)!r}'))
            value = None
        if value is not None and value < 0:
            errors.append(_error(source_file, row, field, f'must be >= 0, got {value}'))
            value = None
        clean[field] = value

    clean['districts'] = normalize_districts(raw.get('districts'))
    clean['river_basin'] = (str(raw['river_basin']).strip() or None) if raw.get('river_basin') else None
    clean['station_id'] = (str(raw['station_id']).strip() or None) if raw.get('station_id') else None
    clean['merged_sources'] = (str(raw['merged_sources']).strip() or None) if raw.get('merged_sources') else None
    clean['notes'] = (str(raw['notes']).strip()[:400] or None) if raw.get('notes') else None

    source_ref = raw.get('source_ref')
    if not source_ref or not str(source_ref).strip():
        errors.append(_error(source_file, row, 'source_ref', 'source_ref is mandatory'))
    clean['source_ref'] = str(source_ref).strip() if source_ref else None

    native_id = raw.get('native_id') or source_ref
    if 'state' in clean:
        clean['event_id'] = make_event_id(source, native_id, clean['state'])
    else:
        clean['event_id'] = None

    if errors:
        return None, errors
    return {column: clean.get(column) for column in CANONICAL_COLUMNS}, []


def validate_batch(records: Iterable[Dict[str, Any]], source_file: str = '<batch>',
                   states: Optional[Sequence[str]] = None,
                   min_year: int = 2015) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Validate many records; also rejects duplicate ``event_id``s."""
    states = list(states or canonical_states())
    cleaned: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for index, record in enumerate(records, start=1):
        clean, problems = validate_event(record, source_file, index, states, min_year)
        if problems:
            errors.extend(problems)
            continue
        if clean['event_id'] in seen:
            errors.append(_error(source_file, index, 'event_id',
                                 f"duplicate event_id {clean['event_id']!r} "
                                 f'(first seen at row {seen[clean["event_id"]]})'))
            continue
        seen[clean['event_id']] = index
        cleaned.append(clean)
    return cleaned, errors
