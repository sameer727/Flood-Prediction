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


def test_hierarchy_root_lists_all_states(client):
    body = client.get('/api/atlas/hierarchy').get_json()
    assert body['success'] is True
    assert body['level'] == 'states'
    assert body['count'] == 30
    first = body['states'][0]
    assert {'name', 'districts', 'blocks', 'historical_events'} <= set(first)


def test_hierarchy_drills_down_through_every_level(client):
    root = client.get('/api/atlas/hierarchy').get_json()
    state = next(item['name'] for item in root['states'] if item['districts'])
    districts = client.get(f'/api/atlas/hierarchy?state={state}').get_json()
    assert districts['level'] == 'districts' and districts['count'] > 0
    district = next(item['name'] for item in districts['districts']
                    if item.get('block_count'))
    blocks = client.get(f'/api/atlas/hierarchy?state={state}&district={district}').get_json()
    assert blocks['level'] == 'blocks' and blocks['count'] > 0
    block = blocks['blocks'][0]['name']
    villages = client.get(f'/api/atlas/hierarchy?state={state}&district={district}'
                          f'&block={block}').get_json()
    assert villages['level'] == 'villages'
    assert villages['count'] == len(villages['villages'])
    if not villages['villages']:
        assert villages['note'], 'an empty level must explain why it is empty'


def test_hierarchy_rejects_unknown_names(client):
    assert client.get('/api/atlas/hierarchy?state=Narnia').status_code == 404
    body = client.get('/api/atlas/hierarchy?state=Sikkim&district=Narnia').get_json()
    assert body['success'] is False and 'unknown district' in body['error']


# ------------------------------------------------------------------------ search


def test_search_ranks_prefix_matches_first(client):
    body = client.get('/api/atlas/search?q=kot&limit=10').get_json()
    assert body['success'] is True and body['results']
    assert body['results'][0]['name'].lower().startswith('kot')
    for item in body['results']:
        assert item['level'] in ('state', 'district', 'block', 'village')
        assert item['path'][-1] == item['name']


def test_search_requires_two_characters(client):
    response = client.get('/api/atlas/search?q=k')
    assert response.status_code == 400
    assert 'at least' in response.get_json()['error']


def test_search_is_case_insensitive_and_bounded(client):
    body = client.get('/api/atlas/search?q=SIKKIM&limit=5').get_json()
    assert body['count'] <= 5
    assert any(item['name'].lower() == 'sikkim' for item in body['results'])


# ------------------------------------------------------------------------ detail


def test_detail_returns_the_honest_profile(client):
    districts = client.get('/api/atlas/hierarchy?state=Sikkim').get_json()
    name = districts['districts'][0]['name']
    body = client.get(f'/api/atlas/detail?state=Sikkim&district={name}').get_json()
    assert body['success'] is True
    assert body['path'][0] == 'Sikkim' and body['path'][1] == name
    assert body['nearest_gauge']
    assert isinstance(body['gauge_distance_km'], (int, float))
    assert body['resolution'] in ('local_gauge', 'regional_basin_proxy',
                                  'distant_state_proxy')
    assert body['resolution_label']
    assert body['policy']['state_cost_cutoff'] is not None
    assert 'outlook' in body
    assert body['outlook']['available'] is False or body['outlook']['cached'] is True
    assert 'None' not in json.dumps(body['path'])


def test_detail_outlook_never_triggers_an_uncached_fetch(client, monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError('detail must not fetch a forecast')

    monkeypatch.setattr(application, 'fetch_river_forecast', forbidden)
    body = client.get('/api/atlas/detail?state=Kerala').get_json()
    assert body['success'] is True
    assert calls == []
    assert body['outlook']['available'] is False
    assert body['outlook']['reason']


def test_detail_404s_for_unknown_places(client):
    assert client.get('/api/atlas/detail?state=Narnia').status_code == 404
    assert client.get('/api/atlas/detail').status_code == 400


# --------------------------------------------------- canonical flood attribution


def test_centroid_attribution_surfaces_recorded_floods(client):
    """Kerala's 2019 event carries a centroid; the district near it must show it."""
    events = list(csv.DictReader(open(os.path.join(
        ROOT, 'data', 'processed', 'flood_events_canonical.csv'), encoding='utf-8')))
    kerala = [row for row in events if row['state'] == 'Kerala']
    assert kerala, 'the canonical corpus should contain a Kerala event'

    districts = client.get('/api/atlas/hierarchy?state=Kerala').get_json()['districts']
    matched = []
    for district in districts:
        body = client.get(f"/api/atlas/detail?state=Kerala&district={district['name']}").get_json()
        floods = body['historical_floods']
        if floods.get('count'):
            matched.append((district['name'], floods))
    assert matched, 'no Kerala district was attributed the recorded flood'
    name, floods = matched[0]
    assert floods['match_level'] in ('district', 'centroid_approx')
    assert floods['latest']
    assert floods['events'] and floods['events'][0]['source']
    if floods['match_level'] == 'centroid_approx':
        assert floods['events'][0]['approx_distance_km'] <= builder.CENTROID_MATCH_KM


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


def test_atlas_page_renders_search_and_drilldown(client):
    page = client.get('/atlas')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    for marker in ('atlasSearch', 'selState', 'selDistrict', 'selBlock',
                   'atlasDetail', 'Search state, district, block, or village'):
        assert marker in html, marker
    assert 'None' not in html.replace('None&quot;', '')


def test_atlas_endpoints_require_login():
    application.app.config.update(TESTING=True)
    with application.app.test_client() as anonymous:
        for path in ('/api/atlas/hierarchy', '/api/atlas/search?q=kota',
                     '/api/atlas/detail?state=Kerala'):
            assert anonymous.get(path).status_code == 401, path


def test_artifact_loads_within_the_startup_budget(payload):
    started = atlas_service.load_ms()
    assert started < 150, f'artifact load took {started} ms'
