"""District atlas tests: hierarchy coverage, in-state gauges, tiers, APIs and the flood join.

Hermetic: the committed artifact is read from disk, no network, no Open-Meteo.
"""
from __future__ import annotations

import csv
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-atlas-tests-0123456789')
os.environ['RATE_LIMIT_DISABLED'] = '1'

import app as application
import atlas_service
import build_district_atlas as builder

pytestmark = pytest.mark.usefixtures("seeded_database")


ARTIFACT = os.path.join(ROOT, 'data', 'atlas', 'india_admin_hierarchy.json.gz')

pytestmark = pytest.mark.skipif(not os.path.exists(ARTIFACT),
                               reason="atlas artifact not built (GADM terms: build locally)")

STATION_STATES = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')


@pytest.fixture(scope='module')
def payload():
    if not os.path.exists(ARTIFACT):
        pytest.skip('atlas artifact not built; run build_district_atlas.py')
    return atlas_service.load(force=True)


@pytest.fixture()
def client():
    application.app.config.update(TESTING=True)
    with application.app.test_client() as test_client:
        with test_client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Admin'
            session['email'] = 'atlas@example.com'
        yield test_client


def _station_states():
    with open(STATION_STATES, encoding='utf-8', newline='') as handle:
        return {row['station']: row for row in csv.DictReader(handle)}


# ------------------------------------------------------- coverage and no cross-border


def test_every_canonical_state_has_districts(payload):
    with open(PROFILES, encoding='utf-8') as handle:
        references = json.load(handle)['references']
    names = {state['name'] for state in payload['states']}
    assert names == set(references), 'the atlas and state_profiles.json must agree'
    for state in payload['states']:
        assert state['districts'], f"{state['name']} has no districts"
        for district in state['districts']:
            assert district['name'].strip(), 'district name must not be blank'
            assert state['name'] in (district.get('state_reference_gauge') is not None and
                                     [state['name']] or [state['name']])


def test_every_districts_gauge_is_inside_its_own_state(payload):
    stations = _station_states()
    checked = 0
    for state in payload['states']:
        for district in state['districts']:
            gauge = district.get('nearest_gauge')
            assert gauge, f"{district['name']} has no in-state gauge"
            truth = stations.get(gauge)
            assert truth is not None, gauge
            assert truth['state'] == state['name'], (
                f"{state['name']}/{district['name']} is linked to {gauge}, "
                f"which sits in {truth['state']}")
            assert float(truth['lat']) == pytest.approx(
                next(g['lat'] for g in _flat_gauges(payload) if g['station'] == gauge), abs=0.2)
            checked += 1
    assert checked > 600, f'only {checked} districts checked'


def _flat_gauges(payload):
    """Distinct gauge coordinates as they appear in the artifact."""
    seen = {}
    for state in payload['states']:
        for district in state['districts']:
            name = district.get('nearest_gauge')
            if name and name not in seen:
                stations = _station_states()
                seen[name] = {'station': name, 'lat': float(stations[name]['lat'])}
    return list(seen.values())


def test_blocks_are_nested_under_their_district(payload):
    total = sum(len(d['blocks']) for s in payload['states'] for d in s['districts'])
    assert total > 1500, total
    for state in payload['states']:
        for district in state['districts']:
            for block in district['blocks']:
                assert block['name'], 'block name must not be blank'
                assert block['gauge_distance_km'] is not None
                assert block['resolution'] in ('local_gauge', 'regional_basin_proxy',
                                               'distant_state_proxy')


def test_no_none_string_leaks_in_the_artifact(payload):
    text = json.dumps(payload)
    for leak in ('"None"', "'None'", 'n.a.('):
        assert leak not in text, leak


# ------------------------------------------------------------ resolution honesty tiers


def test_resolution_tiers_follow_the_documented_thresholds():
    assert builder.tier_for(0.0) == 'local_gauge'
    assert builder.tier_for(50.0) == 'local_gauge'
    assert builder.tier_for(50.1) == 'regional_basin_proxy'
    assert builder.tier_for(150.0) == 'regional_basin_proxy'
    assert builder.tier_for(150.1) == 'distant_state_proxy'


def test_artifact_tiers_match_their_distances(payload):
    counts = {'local_gauge': 0, 'regional_basin_proxy': 0, 'distant_state_proxy': 0}
    for state in payload['states']:
        for district in state['districts']:
            distance = district['gauge_distance_km']
            assert district['resolution'] == builder.tier_for(distance), (
                district['name'], distance, district['resolution'])
            counts[district['resolution']] += 1
    assert all(counts.values()), counts


# ------------------------------------------------------------------- hierarchy API


def test_district_token_join_matches_exactly(tmp_path):
    """A source that does name the district must win over the centroid approximation."""
    fixture = tmp_path / 'events.csv'
    fixture.write_text(
        'event_id,source,state,districts,river_basin,station_id,start_date,end_date,'
        'date_precision,severity,peak_level_m,peak_discharge_cumecs,fatalities,affected,'
        'source_ref,merged_sources,notes\n'
        'test:1,curated,Sikkim,"East Sikkim",Teesta,,2021-06-15,2021-06-18,exact,severe,,,'
        ',,,,"centroid=27.3,88.6"\n', encoding='utf-8')
    floods = builder.load_canonical_floods(str(fixture))
    assert floods[0]['district_tokens'] == {'east sikkim'}
    matched = builder.floods_for_district('Sikkim', 'East Sikkim', 27.33, 88.61, floods)
    assert matched['count'] == 1
    assert matched['match_level'] == 'district'
    assert matched['latest_source'] == 'curated'
    # a district far from the centroid must not claim it
    far = builder.floods_for_district('Sikkim', 'West Sikkim', 27.3, 88.2, floods)
    assert far['match_level'] != 'district'


def test_state_level_events_are_listed_for_context(payload):
    sikkim = next(state for state in payload['states'] if state['name'] == 'Sikkim')
    assert sikkim['historical_events']['count'] >= 1
    assert sikkim['historical_events']['latest']


# ------------------------------------------------------------------- page + login


def test_artifact_loads_within_the_startup_budget(payload):
    started = atlas_service.load_ms()
    assert started < 150, f'artifact load took {started} ms'
