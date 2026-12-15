"""Task #5 tests: 30/30 state coverage, resumable decade collection, no silent zeros.

All hermetic: the collector is exercised with a fake ``station_frame`` so no API call is
made, and the coverage invariants are checked against the committed artifacts.
"""
from __future__ import annotations

import csv
import json
import os
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import build_dated_dataset as collector

NEW_STATIONS = ('Itanagar', 'Kohima', 'Gangtok', 'Karnal', 'Kota', 'Kolkata')


def _frame(station: str, start: str, end: str, *, precip=None, discharge=None) -> pd.DataFrame:
    dates = pd.date_range(start, end, freq='D')
    count = len(dates)
    frame = pd.DataFrame({
        'Date': dates,
        'Station': station,
        'Basin': 'Test',
        'precip': np.full(count, 5.0) if precip is None else precip,
        'soil': np.full(count, 0.25),
        'temp': np.full(count, 27.0),
        'humidity': np.full(count, 70.0),
        'cloud': np.full(count, 40.0),
        'discharge': np.full(count, 900.0) if discharge is None else discharge,
    })
    return frame


@pytest.fixture()
def isolated_parts(tmp_path, monkeypatch):
    """Point the collector's output and manifest at a temp directory."""
    monkeypatch.setattr(collector, 'OUT_DIR', str(tmp_path))
    monkeypatch.setattr(collector, 'STATIONS',
                        [('Testville', 20.0, 80.0, 'Test'), ('Otherton', 21.0, 81.0, 'Test')])
    return tmp_path


# ------------------------------------------------------- resumability / budget


def test_max_requests_stops_cleanly_and_reports_remaining(isolated_parts, monkeypatch, capsys):
    calls = []

    def fake_frame(name, lat, lon, basin, start, end):
        calls.append((name, start, end))
        return _frame(name, start, end)

    monkeypatch.setattr(collector, 'station_frame', fake_frame)
    summary = collector.collect_chunks(start_year=2015, end_year=2024, pause=0,
                                       max_requests=2, max_missing=1.0)
    assert summary['collected'] == 1           # 2 requests buys exactly one chunk
    assert summary['remaining_chunks'] == 3    # 2 stations x 2 chunks, one done
    assert summary['requests_used'] == 2
    assert 'left uncollected' in capsys.readouterr().out


def test_partial_run_then_resume_matches_uninterrupted_run(isolated_parts, monkeypatch):
    def fake_frame(name, lat, lon, basin, start, end):
        return _frame(name, start, end)

    monkeypatch.setattr(collector, 'station_frame', fake_frame)
    collector.collect_chunks(start_year=2015, end_year=2024, pause=0, max_requests=2,
                             max_missing=1.0)
    resumed = collector.collect_chunks(start_year=2015, end_year=2024, pause=0,
                                       max_missing=1.0)
    assert resumed['collected'] == 3 and resumed['remaining_chunks'] == 0

    resumed_frames = {path: pd.read_csv(path) for path in
                      sorted(str(p) for p in isolated_parts.glob('parts/*/*.csv'))}

    # same chunks from a clean directory, no budget limit
    clean = isolated_parts / 'clean'
    collector.OUT_DIR = str(clean)  # type: ignore[misc]
    monkeypatch.setattr(collector, 'OUT_DIR', str(clean))
    collector.collect_chunks(start_year=2015, end_year=2024, pause=0, max_missing=1.0)
    clean_frames = {path.replace(str(clean), 'PARTS'): pd.read_csv(path)
                    for path in sorted(str(p) for p in clean.glob('parts/*/*.csv'))}
    resumed_frames = {path.replace(str(isolated_parts), 'PARTS'): frame
                      for path, frame in resumed_frames.items()}
    assert set(resumed_frames) == set(clean_frames)
    for key in clean_frames:
        pd.testing.assert_frame_equal(resumed_frames[key], clean_frames[key])


def test_decade_chunking_covers_the_range_without_gaps():
    chunks = collector.chunk_bounds(1940, 2024)
    assert chunks[0] == ('1940-1949', 1940, 1949)
    assert chunks[-1][0] == '2020-2024'
    assert len(chunks) == 9
    for (_, _first, last), (_, nxt, _n) in zip(chunks, chunks[1:]):
        assert nxt == last + 1
    assert collector.chunk_bounds(2015, 2024) == [('2015-2019', 2015, 2019),
                                                  ('2020-2024', 2020, 2024)]


def test_deep_history_never_lands_in_the_production_folder(isolated_parts, monkeypatch):
    monkeypatch.setattr(collector, 'station_frame',
                        lambda name, lat, lon, basin, start, end: _frame(name, start, end))
    summary = collector.collect_chunks(start_year=1940, end_year=1949, pause=0,
                                       max_missing=1.0, stations=['Testville'])
    assert summary['deep'] is True
    deep_files = sorted(isolated_parts.glob('parts_deep/*/*.csv'))
    assert deep_files, 'deep history must be written'
    assert not list(isolated_parts.glob('parts/*/*.csv')), 'production parts must stay untouched'


# ------------------------------------------------ validation / no silent zeros


def test_negative_precipitation_is_rejected_loudly(isolated_parts, monkeypatch):
    def fake_frame(name, lat, lon, basin, start, end):
        frame = _frame(name, start, end)
        frame.loc[10, 'precip'] = -3.0
        return frame

    monkeypatch.setattr(collector, 'station_frame', fake_frame)
    summary = collector.collect_chunks(start_year=2015, end_year=2019, pause=0,
                                       max_missing=1.0)
    assert summary['collected'] == 0
    assert any('precip' in failure['reason'] for failure in summary['failures'])
    assert not list(isolated_parts.glob('parts/*/*.csv')), 'a rejected chunk must not be written'


def test_missing_values_are_preserved_as_nan_not_zeroed(isolated_parts, monkeypatch):
    def fake_frame(name, lat, lon, basin, start, end):
        frame = _frame(name, start, end)
        frame.loc[5:8, 'precip'] = np.nan
        frame.loc[5:8, 'discharge'] = np.nan
        return frame

    monkeypatch.setattr(collector, 'station_frame', fake_frame)
    summary = collector.collect_chunks(start_year=2015, end_year=2019, pause=0,
                                       max_missing=1.0, stations=['Testville'])
    assert summary['collected'] == 1
    stored = pd.read_csv(isolated_parts / 'parts' / 'Testville' / '2015-2019.csv')
    assert stored['precip'].isna().sum() == 4, 'missing readings must stay NaN'
    assert stored['discharge'].isna().sum() == 4
    assert not (stored['precip'].fillna(0.0) == 0.0).sum() == 0, 'NaN must not become 0.0'

    manifest = json.load(open(isolated_parts / 'collection_manifest.json', encoding='utf-8'))
    chunk = manifest['stations']['Testville']['chunks']['2015-2019']
    assert chunk['status'] == 'collected'
    assert chunk['missing_rate']['precip'] > 0.0
    assert chunk['rows'] == 5 * 365 + 2 or chunk['rows'] > 1800


def test_missingness_threshold_fails_loudly(isolated_parts, monkeypatch):
    def fake_frame(name, lat, lon, basin, start, end):
        frame = _frame(name, start, end)
        frame['precip'] = np.nan          # 100% missing
        return frame

    monkeypatch.setattr(collector, 'station_frame', fake_frame)
    summary = collector.collect_chunks(start_year=2015, end_year=2019, pause=0,
                                       max_missing=0.35, stations=['Testville'])
    assert summary['collected'] == 0
    assert any('missing for' in failure['reason'] for failure in summary['failures'])
    assert not list(isolated_parts.glob('parts/*/*.csv'))


def test_corrupt_dates_and_duplicates_are_rejected():
    frame = _frame('Testville', '2015-01-01', '2015-01-10')
    bad = frame.copy()
    bad['Date'] = bad['Date'].astype(str)
    bad.loc[3, 'Date'] = 'not-a-date'
    with pytest.raises(collector.ChunkValidationError, match='unparseable dates'):
        collector.validate_chunk(bad, 'Testville', 'chunk')

    duplicated = pd.concat([frame, frame.iloc[[4]]], ignore_index=True)
    with pytest.raises(collector.ChunkValidationError, match='duplicate dates'):
        collector.validate_chunk(duplicated, 'Testville', 'chunk')

    unordered = frame.iloc[::-1].reset_index(drop=True)
    with pytest.raises(collector.ChunkValidationError, match='not monotonic'):
        collector.validate_chunk(unordered, 'Testville', 'chunk')

    with pytest.raises(collector.ChunkValidationError, match='missing columns'):
        collector.validate_chunk(frame.drop(columns=['discharge']), 'Testville', 'chunk')


# ------------------------------------------------- 30/30 coverage invariants


def _load_csv(path):
    with open(path, encoding='utf-8', newline='') as handle:
        return list(csv.DictReader(handle))


def test_every_supported_state_has_an_in_state_gauge_and_a_policy_entry():
    profiles = json.load(open(os.path.join(ROOT, 'data/dated/state_profiles.json'),
                              encoding='utf-8'))
    policy = json.load(open(os.path.join(ROOT, 'data/dated/decision_policy.json'),
                            encoding='utf-8'))
    states_csv = {row['station']: row for row in
                  _load_csv(os.path.join(ROOT, 'data/dated/station_states.csv'))}

    assert not policy['unsupported_states'], policy['unsupported_states']
    profiles_by_state = profiles['profiles']
    assert len(profiles_by_state) == 30, sorted(profiles_by_state)

    references = profiles['references']
    for state in profiles_by_state:
        entry = references.get(state) or {}
        gauge = entry.get('station')
        assert gauge, f'{state} has no gauge in state_profiles.json'
        truth = states_csv.get(gauge)
        assert truth is not None, f'{gauge} missing from station_states.csv'
        assert truth['state'] == state, (
            f'{state} is proxied by {gauge}, which resolves to {truth["state"]!r}')


def test_new_gauges_resolve_inside_their_target_states():
    expected = {'Itanagar': 'Arunachal Pradesh', 'Kohima': 'Nagaland', 'Gangtok': 'Sikkim',
                'Karnal': 'Haryana', 'Kota': 'Rajasthan', 'Kolkata': 'West Bengal'}
    rows = {row['station']: row for row in
            _load_csv(os.path.join(ROOT, 'data/dated/station_states.csv'))}
    for station, state in expected.items():
        assert rows[station]['state'] == state, (station, rows[station]['state'])
        assert rows[station]['in_india'] == 'yes'


def test_every_collected_gauge_has_a_hydrobasins_entry():
    mapping = json.load(open(os.path.join(ROOT, 'data/hydrobasins/station_upstream_basins.json'),
                             encoding='utf-8'))
    stations = mapping['stations']
    profiles = json.load(open(os.path.join(ROOT, 'data/dated/state_profiles.json'),
                              encoding='utf-8'))
    for state, entry in profiles['references'].items():
        if not entry.get('supported'):
            continue
        gauge = entry.get('station')
        assert gauge in stations, f'{state}: {gauge} has no HydroBASINS mapping'
        assert stations[gauge].get('upstream_hybas_ids'), f'{gauge} has no upstream basin ids'


def test_decision_policy_state_cutoffs_are_sane():
    policy = json.load(open(os.path.join(ROOT, 'data/dated/decision_policy.json'),
                            encoding='utf-8'))
    for state, entry in policy['states'].items():
        assert entry['cost_cutoff'] <= 0.5 + 1e-9, (
            f'{state} cutoff {entry["cost_cutoff"]} would silence every alert')
        if entry.get('fitted_cutoff'):
            assert entry['cost_cutoff'] < entry['fitted_cutoff']
            assert 'overall fallback' in entry['cutoff_source']
