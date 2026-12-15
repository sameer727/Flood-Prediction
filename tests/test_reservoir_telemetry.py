"""Reservoir telemetry, linkage and feature tests. Hermetic: no live network, no real data."""
from __future__ import annotations

import json
import os
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import hydrobasins_catchment as hb
import reservoir_basin_link as linking
import reservoir_features as features
import reservoir_telemetry as telemetry

FIXTURES = os.path.join(ROOT, 'tests', 'fixtures')
WRIS_FIXTURE = os.path.join(FIXTURES, 'wris_reservoir_fixture.json')
CWC_FIXTURE = os.path.join(FIXTURES, 'cwc_reservoir_table_fixture.html')


def _wris_payload():
    with open(WRIS_FIXTURE, encoding='utf-8') as handle:
        return json.load(handle)


def _cwc_html():
    with open(CWC_FIXTURE, encoding='utf-8') as handle:
        return handle.read()


# ------------------------------------------------------------------ (a) adapters + drift


def test_adapters_parse_verified_fixtures():
    wris = telemetry.adapt_wris_json(_wris_payload())
    assert wris['status'] == 'ok'
    assert len(wris['rows']) == 2
    assert not wris['problems']
    hirakud = next(row for row in wris['rows'] if row['reservoir_id'] == 'hirakud')
    assert hirakud['state'] == 'Odisha'          # "Orissa" alias normalised
    assert hirakud['pct_full'] == pytest.approx(83.333, abs=1e-3)
    assert hirakud['live_capacity_bcm'] == pytest.approx(5.82)
    assert hirakud['source'] == 'wris'
    assert hirakud['fetched_at'].endswith('Z')

    cwc = telemetry.adapt_cwc_html(_cwc_html())
    assert cwc['status'] == 'ok'
    assert len(cwc['rows']) == 2
    mettur = next(row for row in cwc['rows'] if row['reservoir_id'] == 'mettur')
    assert mettur['water_level_m'] == pytest.approx(112.1)
    assert mettur['outflow_cusecs'] == pytest.approx(12000.0)
    assert mettur['inflow_cusecs'] is None       # blank cell stays missing, not zero


def test_mutated_payloads_raise_schema_drift_not_empty_csv():
    with pytest.raises(telemetry.SchemaDriftError) as missing_array:
        telemetry.adapt_wris_json({'rows': []})
    assert 'reservoir_data' in missing_array.value.missing
    assert missing_array.value.source == 'wris'

    broken = _wris_payload()
    for record in broken['reservoir_data']:
        record.pop('date')
    with pytest.raises(telemetry.SchemaDriftError) as renamed:
        telemetry.adapt_wris_json(broken)
    assert 'date' in renamed.value.missing

    # A page that renders without headers must not silently produce an empty dataset.
    with pytest.raises(telemetry.SchemaDriftError) as drift:
        telemetry.adapt_cwc_html('<html><body><p>Service under maintenance</p></body></html>')
    assert drift.value.status == 200
    with pytest.raises(telemetry.SchemaDriftError):
        telemetry.adapt_cwc_html('<html><table><tbody><tr><td>x</td></tr></tbody></table></html>')

    # HTTP status is carried through for the alerting path.
    with pytest.raises(telemetry.SchemaDriftError) as status:
        telemetry.adapt_wris_json({'detail': 'upstream error'}, status=503)
    assert status.value.status == 503


def test_corrupt_pct_full_is_rejected_loudly():
    payload = _wris_payload()
    payload['reservoir_data'][0]['live_capacity_bcm'] = 0.001   # 4.85 / 0.001 = 4850 %
    result = telemetry.adapt_wris_json(payload)
    assert len(result['rows']) == 1
    rejected = result['problems'][0]['problems']
    assert any('pct_full' in problem for problem in rejected)


def test_ingest_records_schema_drift_instead_of_writing(tmp_path):
    out = tmp_path / 'canonical.csv'
    report = telemetry.ingest(manual_path=str(tmp_path / 'absent.csv'),
                             wris_fixture=WRIS_FIXTURE, out_path=str(out))
    assert report['sources']['manual_csv']['status'] == 'absent'
    assert report['sources']['wris']['rows'] == 2
    assert report['rows_total'] == 2
    assert out.exists()


# ------------------------------------------------------- (b) no silent zeros anywhere


def test_missing_telemetry_stays_nan_and_is_advertised():
    payload = _wris_payload()
    for record in payload['reservoir_data']:
        for key in ('storage_bcm', 'inflow_cusecs', 'outflow_cusecs', 'water_level_m'):
            record[key] = None
    rows = telemetry.adapt_wris_json(payload)['rows']
    assert all(row['storage_bcm'] is None and row['outflow_cusecs'] is None for row in rows)
    assert all(row['pct_full'] is None for row in rows)

    frame = pd.DataFrame([{'date': pd.Timestamp('2024-08-20'), 'reservoir_id': 'hirakud',
                           'pct_full': np.nan, 'outflow_cusecs': np.nan, 'storage_bcm': np.nan,
                           'source': 'wris'}])
    dates = pd.DatetimeIndex(['2024-08-19', '2024-08-20', '2024-08-21'])
    linked = [{'reservoir_id': 'hirakud', 'live_capacity_bcm': 5.82}]
    result = features.gauge_features(linked, frame, dates).set_index('date')

    assert result['up_res_telemetry_available'].tolist() == [0, 0, 0]
    for column in ('up_res_pct_full_weighted', 'up_res_pct_full_max',
                   'up_res_outflow_total', 'up_res_outflow_ratio_7d'):
        assert result[column].isna().all(), f'{column} must not be imputed with 0'


def test_gauge_with_no_linked_reservoir_reports_zero_availability():
    frame = features.load_telemetry.__wrapped__() if hasattr(
        features.load_telemetry, '__wrapped__') else pd.DataFrame(
        columns=['date', 'reservoir_id', 'pct_full', 'outflow_cusecs', 'storage_bcm', 'source'])
    dates = pd.DatetimeIndex(['2024-08-20'])
    result = features.gauge_features([], frame, dates)
    assert result['up_res_telemetry_available'].tolist() == [0]
    assert result['up_res_pct_full_weighted'].isna().all()


def test_real_telemetry_produces_capacity_weighted_features():
    rows = [
        {'reservoir_id': 'a', 'pct_full': 90.0, 'outflow_cusecs': 60000.0},
        {'reservoir_id': 'b', 'pct_full': 40.0, 'outflow_cusecs': 0.0},
        {'reservoir_id': 'b', 'pct_full': None, 'outflow_cusecs': None},
    ]
    frame = pd.DataFrame(rows)
    frame['date'] = pd.to_datetime(['2024-08-20', '2024-08-20', '2024-08-21'])
    frame['source'] = 'manual_csv'
    dates = pd.DatetimeIndex(['2024-08-20', '2024-08-21'])
    linked = [{'reservoir_id': 'a', 'live_capacity_bcm': 6.0},
              {'reservoir_id': 'b', 'live_capacity_bcm': 2.0}]
    result = features.gauge_features(linked, frame, dates).set_index('date')

    weighted = result.loc[pd.Timestamp('2024-08-20'), 'up_res_pct_full_weighted']
    assert weighted == pytest.approx((90.0 * 6 + 40.0 * 2) / 8)
    assert result.loc[pd.Timestamp('2024-08-20'), 'up_res_pct_full_max'] == pytest.approx(90.0)
    assert result.loc[pd.Timestamp('2024-08-20'), 'up_res_outflow_total'] == pytest.approx(60000.0)
    assert result.loc[pd.Timestamp('2024-08-20'), 'up_res_spill_risk'] == pytest.approx(1.0)
    assert result.loc[pd.Timestamp('2024-08-20'), 'up_res_telemetry_available'] == 1
    # day 2 only has 'b' with no reading -> weighted falls back to NaN, availability 0
    assert result.loc[pd.Timestamp('2024-08-21'), 'up_res_telemetry_available'] == 0


# ------------------------------------------------------------- (c) idempotent upsert


def test_upsert_is_idempotent_on_reservoir_date_source(tmp_path):
    out = tmp_path / 'canonical.csv'
    first = telemetry.ingest(manual_path=str(tmp_path / 'absent.csv'),
                             wris_fixture=WRIS_FIXTURE, out_path=str(out))
    assert first['rows_total'] == 2 and first['added'] == 2

    second = telemetry.ingest(manual_path=str(tmp_path / 'absent.csv'),
                              wris_fixture=WRIS_FIXTURE, out_path=str(out))
    assert second['rows_total'] == 2
    assert second['added'] == 0 and second['updated'] == 0

    rows = telemetry.read_canonical(str(out))
    keys = [(row['reservoir_id'], row['date'], row['source']) for row in rows]
    assert len(keys) == len(set(keys))


def test_upsert_updates_changed_value_without_duplicating():
    existing = [{'reservoir_id': 'hirakud', 'date': '2024-08-20', 'source': 'wris',
                 'pct_full': '80.0'}]
    incoming = [{'reservoir_id': 'hirakud', 'date': '2024-08-20', 'source': 'wris',
                 'pct_full': '83.3'}]
    merged, stats = telemetry.upsert(existing, incoming)
    assert stats == {'added': 0, 'updated': 1, 'total': 1}
    assert merged[0]['pct_full'] == '83.3'


# ------------------------------------------- (d) synthetic DAG: upstream only, no radius


def _synthetic_dag():
    """Polygon 1 (dam A) -> 2 (gauge basin) -> 3;  4 is adjacent;  5 drains into 3 (below gauge)."""
    topology = hb.build_topology([
        {'HYBAS_ID': 1, 'NEXT_DOWN': 2, 'SUB_AREA': 500.0},
        {'HYBAS_ID': 2, 'NEXT_DOWN': 3, 'SUB_AREA': 500.0},
        {'HYBAS_ID': 3, 'NEXT_DOWN': 0, 'SUB_AREA': 500.0},
        {'HYBAS_ID': 4, 'NEXT_DOWN': 999, 'SUB_AREA': 500.0},   # adjacent watershed
        {'HYBAS_ID': 5, 'NEXT_DOWN': 3, 'SUB_AREA': 500.0},     # joins downstream of gauge
    ])
    return topology


def test_upstream_ids_never_include_downstream_polygons():
    topology = _synthetic_dag()
    assert set(hb.upstream_ids(topology, 2)) == {1, 2}
    assert set(hb.upstream_ids(topology, 3)) == {1, 2, 3, 5}
    assert 5 not in set(hb.upstream_ids(topology, 2))


def test_linkage_uses_upstream_set_not_radius():
    topology = _synthetic_dag()
    gauge_upstream = set(hb.upstream_ids(topology, 2))
    stations = {'GaugeTown': {'lat': 20.0, 'lon': 80.0, 'hybas_id': 2, 'state': 'Maharashtra',
                              'upstream_hybas_ids': sorted(gauge_upstream)}}
    reservoirs = [
        {'reservoir_id': 'dam-a', 'reservoir_name': 'Dam A', 'lat': 20.1, 'lon': 80.1,
         'live_capacity_bcm': 5.0},                                    # upstream: linked
        {'reservoir_id': 'dam-down', 'reservoir_name': 'Dam Down', 'lat': 20.02, 'lon': 80.02,
         'live_capacity_bcm': 3.0},                                    # downstream: excluded
        {'reservoir_id': 'dam-adj', 'reservoir_name': 'Dam Adjacent', 'lat': 20.05, 'lon': 80.05,
         'live_capacity_bcm': 4.0},                                    # adjacent: excluded
        {'reservoir_id': 'dam-far', 'reservoir_name': 'Dam Far', 'lat': 26.0, 'lon': 88.0,
         'live_capacity_bcm': 9.0},                                    # upstream but 900 km
    ]
    basins = {'dam-a': {'hybas_id': 1}, 'dam-down': {'hybas_id': 3},
              'dam-adj': {'hybas_id': 4}, 'dam-far': {'hybas_id': 1}}

    payload = linking.link(reservoirs, basins, stations)
    entry = payload['gauges']['GaugeTown']
    linked_ids = [row['reservoir_id'] for row in entry['upstream_reservoirs']]
    assert linked_ids == ['dam-a']
    assert entry['total_upstream_capacity_bcm'] == pytest.approx(5.0)

    reasons = {item['reservoir_name']: item['reason'] for item in payload['diagnostics']['unmapped']}
    assert 'Dam Down' in reasons and 'Dam Adjacent' in reasons
    assert any('km away' in reason for name, reason in reasons.items() if name == 'Dam Far')
    assert payload['diagnostics']['reservoirs_linked'] == 1
    assert payload['diagnostics']['gauges_with_reservoir'] == 1


# ------------------------------------------------------------------------- (e) causal


def test_perturbing_tomorrow_does_not_change_today():
    dates = pd.date_range('2024-08-01', periods=10, freq='D')
    base = pd.DataFrame({
        'date': dates, 'reservoir_id': 'a', 'source': 'manual_csv',
        'pct_full': np.linspace(70.0, 88.0, 10),
        'outflow_cusecs': np.linspace(10000.0, 40000.0, 10),
        'storage_bcm': np.linspace(4.0, 5.2, 10),
    })
    linked = [{'reservoir_id': 'a', 'live_capacity_bcm': 6.0}]

    before = features.gauge_features(linked, base, pd.DatetimeIndex(dates)).set_index('date')
    perturbed = base.copy()
    perturbed.loc[perturbed.index[-1], 'pct_full'] = 100.0     # last day only
    perturbed.loc[perturbed.index[-1], 'outflow_cusecs'] = 250000.0
    after = features.gauge_features(linked, perturbed, pd.DatetimeIndex(dates)).set_index('date')

    cutoff = dates[-1]
    for column in ('up_res_pct_full_weighted', 'up_res_pct_full_max',
                   'up_res_outflow_total', 'up_res_outflow_ratio_7d',
                   'up_res_telemetry_available'):
        pd.testing.assert_series_equal(before.loc[:cutoff - pd.Timedelta(days=1), column],
                                       after.loc[:cutoff - pd.Timedelta(days=1), column],
                                       check_names=False)
    assert after.loc[cutoff, 'up_res_pct_full_max'] == pytest.approx(100.0)


def test_committed_link_artifact_matches_registry():
    path = os.path.join(ROOT, 'data', 'hydrobasins', 'reservoir_gauge_links.json')
    if not os.path.exists(path):
        pytest.skip('linkage artifact not built')
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    assert payload['diagnostics']['reservoirs_total'] == len(linking.load_registry())
    assert payload['gauges']
    for entry in payload['gauges'].values():
        capacity = sum(row['live_capacity_bcm'] or 0.0 for row in entry['upstream_reservoirs'])
        assert entry['total_upstream_capacity_bcm'] == pytest.approx(capacity, abs=1e-3)
        for row in entry['upstream_reservoirs']:
            assert row['distance_km'] <= payload['diagnostics']['max_link_km']
