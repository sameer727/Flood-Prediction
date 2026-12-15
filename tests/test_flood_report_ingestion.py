"""Task #1: real flood report ingestion, validation, deduplication and evaluation.

Every test uses local fixtures written into a temporary directory: nothing here
touches the network, the real raw drop zones, or the shipped decision policy.
"""
import csv
import hashlib
import json
import os

import pandas as pd
import pytest

import evaluate_on_real_floods as evaluation
import flood_event_schema as schema
import ingest_flood_reports as ingestion

STATES = schema.canonical_states()


# --------------------------------------------------------------------------- fixtures


def write_csv(path, rows, fieldnames=None):
    fieldnames = fieldnames or list(rows[0].keys())
    with open(path, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def emdat_row(**overrides):
    row = {
        'DisNo.': '2020-0123-IND', 'ISO': 'IND', 'Disaster Type': 'Flood',
        'Disaster Subtype': 'Riverine flood', 'Location': 'Assam',
        'River Basin': 'Brahmaputra', 'Admin Units': '', 'GADM Admin Units': '',
        'Start Year': '2020', 'Start Month': '7', 'Start Day': '19',
        'End Year': '2020', 'End Month': '7', 'End Day': '25',
        'Total Deaths': '12', 'Total Affected': '45000', 'External IDs': '',
    }
    row.update(overrides)
    return row


def make_drop_zones(root):
    for sub in ('emdat', 'indofloods', 'sdma_ndma'):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    return root


# ------------------------------------------------------------------- schema behaviour


def test_state_aliases_resolve_and_unknown_tokens_do_not():
    assert schema.canonical_state('Orissa') == 'Odisha'
    assert schema.canonical_state('Uttaranchal') == 'Uttarakhand'
    assert schema.canonical_state('Telengana') == 'Telangana'
    assert schema.canonical_state('Chattisgarh') == 'Chhattisgarh'
    assert schema.canonical_state('Tamilnadu') == 'Tamil Nadu'
    assert schema.canonical_state('NCT of Delhi') == 'Delhi'
    assert schema.canonical_state('J&K') == 'Jammu & Kashmir'
    assert schema.canonical_state('jammu and kashmir') == 'Jammu & Kashmir'
    assert schema.canonical_state('Atlantis') is None
    assert schema.canonical_state('MP') is None, 'ambiguous tokens must not be guessed'


def test_event_id_is_deterministic_and_includes_the_state_slug():
    first = schema.make_event_id('emdat', '2023-0412-IND', 'Assam')
    second = schema.make_event_id('emdat', '2023-0412-IND', 'Assam')
    assert first == second == 'emdat:2023-0412-IND:assam'
    assert schema.make_event_id('sdma_ndma', 'AS-1', 'Jammu & Kashmir') == \
        'sdma_ndma:AS-1:jammu-kashmir'


def test_validate_event_reports_each_failure_precisely():
    clean, errors = schema.validate_event({
        'source': 'emdat', 'state': 'Atlantis',
        'start_date': '2020-06-10', 'end_date': '2020-06-01',
        'severity': 'apocalypse', 'fatalities': -5, 'source_ref': '',
    })
    assert clean is None
    fields = {error['field'] for error in errors}
    assert {'state', 'end_date', 'severity', 'fatalities', 'source_ref'} <= fields
    for error in errors:
        assert set(error) == {'file', 'row', 'field', 'reason'}


# ------------------------------------------------------------------- EM-DAT adapter


def test_emdat_filters_and_splits_multi_state_locations(tmp_path):
    path = write_csv(os.path.join(str(tmp_path), 'emdat.csv'), [
        emdat_row(**{'Location': 'Assam, Bihar and West Bengal'}),
        emdat_row(**{'DisNo.': '2020-9999-PAK', 'ISO': 'PAK', 'Location': 'Punjab'}),
        emdat_row(**{'DisNo.': '2020-8888-IND', 'Disaster Type': 'Earthquake'}),
    ])
    rows, stats = ingestion.adapt_emdat(path, STATES)
    states = [row['state'] for row in rows]
    assert states == ['Assam', 'Bihar', 'West Bengal'], 'multi-state rows expand per state'
    assert stats['skipped_non_india'] == 1 and stats['skipped_not_flood'] == 1


def test_emdat_reads_gadm_admin_units_json(tmp_path):
    gadm = json.dumps([{'ADM1_NAME': 'Kerala', 'ADM2_NAME': 'Wayanad'},
                       {'ADM1_NAME': 'Karnataka', 'ADM2_NAME': 'Kodagu'}])
    path = write_csv(os.path.join(str(tmp_path), 'emdat.csv'), [
        emdat_row(**{'GADM Admin Units': gadm, 'Location': ''}),
    ])
    rows, _stats = ingestion.adapt_emdat(path, STATES)
    assert sorted(row['state'] for row in rows) == ['Karnataka', 'Kerala']
    assert rows[0]['districts'] and 'Wayanad' in rows[0]['districts']


def test_emdat_missing_start_day_becomes_month_only(tmp_path):
    path = write_csv(os.path.join(str(tmp_path), 'emdat.csv'), [
        emdat_row(**{'Start Day': '', 'End Day': '', 'Start Month': '7', 'End Month': '7'}),
    ])
    rows, _stats = ingestion.adapt_emdat(path, STATES)
    assert rows[0]['date_precision'] == 'month_only'
    assert rows[0]['start_date'] == '2020-07-01'
    assert rows[0]['end_date'] == '2020-07-31'


def test_emdat_xlsx_is_supported(tmp_path):
    path = os.path.join(str(tmp_path), 'emdat.xlsx')
    pd.DataFrame([emdat_row()]).to_excel(path, index=False)
    rows, _stats = ingestion.adapt_emdat(path, STATES)
    assert rows and rows[0]['state'] == 'Assam'


def test_emdat_severity_heuristic_is_documented_and_applied(tmp_path):
    path = write_csv(os.path.join(str(tmp_path), 'emdat.csv'), [
        emdat_row(**{'DisNo.': 'A', 'Total Deaths': '60', 'Total Affected': '10'}),
        emdat_row(**{'DisNo.': 'B', 'Total Deaths': '1', 'Total Affected': '150000'}),
        emdat_row(**{'DisNo.': 'C', 'Total Deaths': '0', 'Total Affected': '5'}),
    ])
    rows, _stats = ingestion.adapt_emdat(path, STATES)
    assert [row['severity'] for row in rows] == ['severe_flood', 'severe_flood', 'flood']


# -------------------------------------------------------------- INDOFLOODS adapter


def test_indofloods_joins_station_metadata_for_state_and_basin(tmp_path):
    events = write_csv(os.path.join(str(tmp_path), 'indofloods_events.csv'), [
        {'EventID': 'IF-00142', 'GaugeID': 'G-77', 'Start Date': '2021-08-10',
         'End Date': '2021-08-16', 'Peak Flood Level (m)': '8.4', 'Peak Discharge': '31000',
         'Flood Type': 'Severe Flood'},
    ])
    stations = write_csv(os.path.join(str(tmp_path), 'indofloods_stations.csv'), [
        {'GaugeID': 'G-77', 'State': 'Orissa', 'Basin': 'Mahanadi'},
    ])
    rows, stats = ingestion.adapt_indofloods(events, stations, STATES)
    assert rows[0]['station_id'] == 'G-77'
    assert rows[0]['state'] == 'Orissa', 'normalisation happens in validate_event'
    assert rows[0]['river_basin'] == 'Mahanadi'
    assert float(rows[0]['peak_level_m']) == 8.4
    assert float(rows[0]['peak_discharge_cumecs']) == 31000
    assert stats['metadata_join_misses'] == 0

    clean, errors = schema.validate_event(rows[0], 'events.csv', 1, STATES, min_year=2019)
    assert not errors
    assert clean['state'] == 'Odisha' and clean['severity'] == 'severe_flood'


def test_indofloods_without_ganga_or_brahmaputra_coverage_is_not_an_error(tmp_path):
    events = write_csv(os.path.join(str(tmp_path), 'indofloods_events.csv'), [
        {'EventID': 'IF-1', 'GaugeID': 'G-1', 'State': 'Kerala',
         'Start Date': '2020-08-01', 'End Date': '2020-08-05', 'Basin': 'Periyar'},
    ])
    rows, stats = ingestion.adapt_indofloods(events, None, STATES)
    assert len(rows) == 1
    assert stats['basins'] == {'Periyar': 1}
    assert stats['metadata_join_misses'] == 0, 'no metadata file means no join attempt'


# ------------------------------------------------- SDMA / curated and quarantine


def test_sdma_invalid_rows_are_reported_not_silently_dropped(tmp_path):
    raw = make_drop_zones(str(tmp_path / 'raw'))
    write_csv(os.path.join(raw, 'sdma_ndma', 'bulletins.csv'), [
        {'report_id': 'AS-1', 'state': 'Assam', 'start_date': '2023-06-18',
         'end_date': '2023-06-24', 'fatalities': '0', 'source_ref': 'https://x/1'},
        {'report_id': 'AS-2', 'state': 'Assam', 'start_date': '2023-07-10',
         'end_date': '2023-07-01', 'source_ref': 'https://x/2'},
        {'report_id': 'AS-3', 'state': 'Assam', 'start_date': '2023-08-01',
         'end_date': '2023-08-02', 'fatalities': '-3', 'source_ref': 'https://x/3'},
        {'report_id': 'AS-4', 'state': 'Atlantis', 'start_date': '2023-08-01',
         'end_date': '2023-08-02', 'source_ref': 'https://x/4'},
    ])
    result = ingestion.ingest(raw_dir=raw, curated_path='', min_year=2019)
    report = result['report']
    assert report['rows_valid'] == 1
    assert report['error_count'] >= 3
    assert len(result['quarantine']) == 3
    reasons = ' '.join(f"{error['field']} {error['reason']}" for error in result['errors'])
    assert 'end_date' in reasons and 'fatalities' in reasons and 'state' in reasons

    exit_code = ingestion.main(['--raw-dir', raw, '--curated', '',
                                '--out', os.path.join(str(tmp_path), 'out.csv'),
                                '--report', os.path.join(str(tmp_path), 'report.json')])
    assert exit_code == 1, 'validation errors must fail loudly without quarantine'

    quarantine_path = os.path.join(str(tmp_path), 'quarantined.csv')
    exit_code = ingestion.main(['--raw-dir', raw, '--curated', '',
                                '--out', os.path.join(str(tmp_path), 'out.csv'),
                                '--report', os.path.join(str(tmp_path), 'report.json'),
                                '--quarantine-out', quarantine_path,
                                '--quarantine-invalid'])
    assert exit_code == 0
    assert os.path.exists(quarantine_path)
    quarantined = pd.read_csv(quarantine_path)
    assert len(quarantined) == 3 and quarantined['reasons'].notna().all()


def test_curated_migration_preserves_all_rows_and_detail(tmp_path):
    curated = write_csv(os.path.join(str(tmp_path), 'curated.csv'), [
        {'began': '2019-08-08', 'ended': '2019-08-15', 'latitude': '11.3',
         'longitude': '76.3', 'country': 'India', 'region': 'Kerala',
         'severity': 'high', 'confidence': 'high', 'note': 'Kerala floods'},
    ])
    result = ingestion.ingest(raw_dir=make_drop_zones(str(tmp_path / 'raw')),
                              curated_path=curated, min_year=2019)
    events = result['events']
    assert len(events) == 1
    event = events[0]
    assert event['event_id'] == 'curated:2019-08-08:kerala'
    assert event['severity'] == 'severe_flood', 'high maps to severe_flood'
    assert 'Kerala floods' in event['notes'] and 'confidence=high' in event['notes']
    assert 'centroid=11.3,76.3' in event['notes'], 'coordinates must not be lost'


# ----------------------------------------------------------------- deduplication


def _canonical(source, state, start, end, station=None, native='N1', severity='flood',
               precision='exact', deaths=None):
    clean, errors = schema.validate_event({
        'source': source, 'state': state, 'start_date': start, 'end_date': end,
        'date_precision': precision, 'severity': severity, 'station_id': station,
        'fatalities': deaths, 'source_ref': native, 'native_id': native,
    }, 'fixture.csv', 1, STATES, min_year=2019)
    assert not errors, errors
    return clean


def test_deduplication_merges_overlaps_with_precedence_and_provenance():
    emdat = _canonical('emdat', 'Assam', '2023-06-16', '2023-06-26', native='E1',
                       deaths=8, precision='month_only')
    sdma = _canonical('sdma_ndma', 'Assam', '2023-06-18', '2023-06-24', native='AS-1',
                      severity='severe_flood')
    merged, stats = ingestion.deduplicate([emdat, sdma])
    assert stats['pre_dedup'] == 2 and stats['post_dedup'] == 1
    event = merged[0]
    assert event['source'] == 'sdma_ndma', 'sdma outranks emdat'
    assert event['date_precision'] == 'exact', 'exact precision beats month_only'
    assert event['start_date'] == '2023-06-18'
    assert event['fatalities'] == 8, 'null fields are filled from the other record'
    assert 'sdma_ndma:AS-1:assam' in event['merged_sources']
    assert 'emdat:E1:assam' in event['merged_sources']


def test_deduplication_keeps_distant_events_and_distinct_stations_separate():
    far_apart = [_canonical('sdma_ndma', 'Assam', '2023-06-18', '2023-06-24', native='A'),
                 _canonical('sdma_ndma', 'Assam', '2023-07-18', '2023-07-24', native='B')]
    merged, stats = ingestion.deduplicate(far_apart)
    assert stats['post_dedup'] == 2

    other_station = [_canonical('indofloods', 'Assam', '2023-06-18', '2023-06-24',
                                station='G-1', native='I1'),
                     _canonical('indofloods', 'Assam', '2023-06-20', '2023-06-26',
                                station='G-2', native='I2')]
    merged, stats = ingestion.deduplicate(other_station)
    assert stats['post_dedup'] == 2, 'two different gauges never merge'


def test_deduplication_prefers_indofloods_over_everything():
    records = [_canonical('emdat', 'Kerala', '2021-10-15', '2021-10-22', native='E'),
               _canonical('curated', 'Kerala', '2021-10-15', '2021-10-22', native='C'),
               _canonical('sdma_ndma', 'Kerala', '2021-10-16', '2021-10-21', native='S'),
               _canonical('indofloods', 'Kerala', '2021-10-15', '2021-10-20',
                          station='G-9', native='I')]
    merged, _stats = ingestion.deduplicate(records)
    assert len(merged) == 1
    assert merged[0]['source'] == 'indofloods'
    assert merged[0]['station_id'] == 'G-9'
    assert len(merged[0]['merged_sources'].split('|')) == 4


def test_ingestion_is_idempotent(tmp_path):
    raw = make_drop_zones(str(tmp_path / 'raw'))
    write_csv(os.path.join(raw, 'sdma_ndma', 'b.csv'), [
        {'report_id': 'AS-1', 'state': 'Assam', 'start_date': '2023-06-18',
         'end_date': '2023-06-24', 'source_ref': 'https://x/1'},
    ])
    first = ingestion.ingest(raw_dir=raw, curated_path='', min_year=2019)['events']
    second = ingestion.ingest(raw_dir=raw, curated_path='', min_year=2019)['events']
    assert first == second


# ------------------------------------------------- evaluation hook (no policy writes)


def test_canonical_evaluation_uses_metrics_and_never_touches_the_policy(tmp_path,
                                                                      monkeypatch):
    policy_path = os.path.join(ROOT_POLICY)
    assert os.path.exists(policy_path), 'run calibrate_decision_policy.py first'
    before = hashlib.sha256(open(policy_path, 'rb').read()).hexdigest()

    canonical = os.path.join(str(tmp_path), 'canonical.csv')
    write_csv(canonical, [{
        'event_id': 'curated:2024-06-15:assam', 'source': 'curated', 'state': 'Assam',
        'districts': '', 'river_basin': '', 'station_id': '',
        'start_date': '2024-06-15', 'end_date': '2024-07-15', 'date_precision': 'exact',
        'severity': 'severe_flood', 'peak_level_m': '', 'peak_discharge_cumecs': '',
        'fatalities': '', 'affected': '', 'source_ref': 'curated', 'merged_sources': '',
        'notes': '',
    }, {
        'event_id': 'curated:2024-07-01:bihar', 'source': 'curated', 'state': 'Bihar',
        'districts': '', 'river_basin': '', 'station_id': '',
        'start_date': '2024-07-01', 'end_date': '2024-07-31', 'date_precision': 'month_only',
        'severity': 'flood', 'peak_level_m': '', 'peak_discharge_cumecs': '',
        'fatalities': '', 'affected': '', 'source_ref': 'curated', 'merged_sources': '',
        'notes': '',
    }])
    monkeypatch.setattr(evaluation, 'CANONICAL_WINDOWS',
                        {'holdout fixture': ('2024-01-01', '2024-12-31')})
    results = evaluation.evaluate_canonical(canonical_path=canonical, exact_only=True)
    window = results['windows']['holdout fixture']
    metrics = window['metrics']

    assert window['events_in_window'] == 1, 'month_only events are excluded from exact scoring'
    assert window['events_imprecise_excluded'] == 1
    assert metrics is not None
    for key in ('roc_auc', 'pr_auc', 'event_recall'):
        assert key in metrics
    for key in ('brier', 'ece', 'f2', 'missed_flood_rate', 'precision', 'recall'):
        assert key in metrics['at_global_cutoff'], key
    assert set(metrics['per_state']) == {'Assam'}

    after = hashlib.sha256(open(policy_path, 'rb').read()).hexdigest()
    assert before == after, 'evaluation must never rewrite decision_policy.json'


def test_evaluation_refuses_implausibly_distant_state_gauges():
    import pandas as pd
    events = pd.DataFrame([{
        'event_id': 'curated:2022-09-05:karnataka', 'state': 'Karnataka',
        'station_id': '', 'start_date': pd.Timestamp('2022-09-05'),
        'end_date': pd.Timestamp('2022-09-06'),
    }])
    frame = pd.DataFrame({
        'Date': pd.to_datetime(['2022-09-05', '2022-09-06']),
        'Station': ['Panaji', 'Panaji'],
        'probability': [0.9, 0.9],
    })
    state_stations = {'Karnataka': {'station': 'Panaji', 'distance_km': 203.0}}
    matched, unmatched = evaluation.match_events_to_station_days(events, frame, state_stations)
    assert not matched
    assert unmatched and 'refusing to attribute' in unmatched[0]['reason']


ROOT_POLICY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           'data', 'dated', 'decision_policy.json')

def test_include_curated_never_overwrites_the_gfd_baseline_fixture(tmp_path, monkeypatch):
    """The 2018 GFD baseline must stay comparable: curated labels get their own file."""
    baseline = tmp_path / 'baseline.csv'
    baseline.write_text('sentinel', encoding='utf-8')
    curated = tmp_path / 'curated.csv'
    monkeypatch.setattr(evaluation, 'LABELLED', str(baseline))
    monkeypatch.setattr(evaluation, 'LABELLED_CURATED', str(curated))
    monkeypatch.setattr(evaluation, 'rebuild_labels',
                        lambda *args, **kwargs: pd.DataFrame({
                            'Date': pd.to_datetime(['2019-01-01']), 'Target': [1]}))
    evaluation.main(['--rebuild-labels', '--include-curated'])
    assert baseline.read_text(encoding='utf-8') == 'sentinel',         'the GFD-only baseline fixture must never be overwritten'
    assert curated.exists(), 'curated labels belong in their own file'
