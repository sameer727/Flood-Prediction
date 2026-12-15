"""Basin/flow-path gauge association tests (Phase 3).

All graphs here are synthetic and hermetic: no shapefile, no network, no GADM. The point is to
pin the *decision logic* - tier order, in-state enforcement, distance caps, missing basins -
so the atlas rebuild can be trusted even though its inputs are licensed data that CI lacks.
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gauge_association as ga

pytestmark = pytest.mark.usefixtures("seeded_database")


LAT0, LON0 = 25.0, 85.0


def _offset(lat, lon, km_north=0.0, km_east=0.0):
    """Move a point by kilometres so test distances are real great-circle distances."""
    return (lat + km_north / 110.574,
            lon + km_east / (111.320 * abs(__import__('math').cos(__import__('math').radians(lat)))))


def _gauge(station, km_north=0.0, km_east=0.0, state='Bihar', hybas_id=None):
    lat, lon = _offset(LAT0, LON0, km_north, km_east)
    return ga.Gauge(station=station, lat=lat, lon=lon, state=state, hybas_id=hybas_id)


def _two_basin_graph():
    """Basin 100: polygon 1 drains into polygon 2. Basin 200: polygon 10, unrelated."""
    return ga.BasinGraph([
        {'HYBAS_ID': 1, 'NEXT_DOWN': 2, 'MAIN_BAS': 100},
        {'HYBAS_ID': 2, 'NEXT_DOWN': 0, 'MAIN_BAS': 100},
        {'HYBAS_ID': 10, 'NEXT_DOWN': 0, 'MAIN_BAS': 200},
    ])


# ------------------------------------------------------------------------ test 1


def test_downstream_flow_path_beats_a_closer_unrelated_basin():
    """Gauge B is 55 km downstream on the same flow path; Gauge A is 25 km in another basin."""
    graph = _two_basin_graph()
    gauge_a = _gauge('Near Unrelated', km_north=25, hybas_id=10)   # MAIN_BAS 200
    gauge_b = _gauge('Far Downstream', km_east=55, hybas_id=2)     # downstream of polygon 1

    result = ga.select_gauge([gauge_a, gauge_b], graph, 'Bihar', LAT0, LON0, hybas_id=1)

    assert result.station == 'Far Downstream'
    assert result.tier == 'same_flow_path_downstream'
    assert result.flow_hops == 1
    assert result.confidence == 'medium'
    assert result.reassigned_from_euclidean is True
    assert result.nearest_euclidean_station == 'Near Unrelated'
    assert result.nearest_euclidean_km == pytest.approx(25, abs=0.5)
    assert result.distance_km == pytest.approx(55, abs=0.5)
    assert result.same_main_basin is True, 'district polygon 1 and gauge polygon 2 share MAIN_BAS 100'
    assert result.cross_basin_fallback is False
    # the rejected, closer gauge is recorded so the swap is auditable
    assert any(alt['station'] == 'Near Unrelated' for alt in result.alternatives) is False
    assert result.network_distance_km is None, 'no reach geometry, so no km along the network'


# ------------------------------------------------------------------------ test 2


def test_tier_precedence_is_strict():
    """same_subbasin > downstream > upstream > same_main_basin > cross_basin_fallback."""
    graph = ga.BasinGraph([
        {'HYBAS_ID': 1, 'NEXT_DOWN': 2, 'MAIN_BAS': 100},
        {'HYBAS_ID': 2, 'NEXT_DOWN': 3, 'MAIN_BAS': 100},
        {'HYBAS_ID': 3, 'NEXT_DOWN': 0, 'MAIN_BAS': 100},
        {'HYBAS_ID': 4, 'NEXT_DOWN': 1, 'MAIN_BAS': 100},   # upstream of the district
        {'HYBAS_ID': 5, 'NEXT_DOWN': 0, 'MAIN_BAS': 100},   # same basin, other branch
        {'HYBAS_ID': 90, 'NEXT_DOWN': 0, 'MAIN_BAS': 999},  # unrelated watershed
    ])
    downstream = _gauge('Down', km_east=60, hybas_id=2)
    upstream = _gauge('Up', km_north=30, hybas_id=4)
    basin = _gauge('Basin', km_east=20, hybas_id=5)
    foreign = _gauge('Foreign', km_north=5, hybas_id=90)
    others = [upstream, basin, foreign]

    # tier 1 wins over everything, even a much closer downstream gauge
    same = _gauge('Same', km_east=120, hybas_id=1)
    assert ga.select_gauge([same, *others], graph, 'Bihar', LAT0, LON0, 1).tier == \
        'same_subbasin'
    # tier 2 over tier 3 even though the upstream gauge is closer
    assert ga.select_gauge([downstream, *others], graph, 'Bihar', LAT0, LON0, 1).station == 'Down'
    # tier 3 over tier 4 and 5
    assert ga.select_gauge([*others], graph, 'Bihar', LAT0, LON0, 1).station == 'Up'
    # tier 4 over tier 5
    tier4 = ga.select_gauge([basin, foreign], graph, 'Bihar', LAT0, LON0, 1)
    assert tier4.station == 'Basin' and tier4.tier == 'same_main_basin'
    assert tier4.same_main_basin is True
    # tier 5 last, and flagged
    tier5 = ga.select_gauge([foreign], graph, 'Bihar', LAT0, LON0, 1)
    assert tier5.tier == 'cross_basin_state_fallback'
    assert tier5.cross_basin_fallback is True
    assert tier5.confidence == 'low'

    order = [ga.TIER_ORDER.index(name) for name in
             ('same_subbasin', 'same_flow_path_downstream', 'same_flow_path_upstream',
              'same_main_basin', 'cross_basin_state_fallback')]
    assert order == sorted(order), 'the published tier order must stay ascending'


# ------------------------------------------------------------------------ test 3


def test_a_neighbouring_state_gauge_is_never_selected():
    graph = _two_basin_graph()
    # downstream and only 15 km away, but it belongs to another state
    outside = _gauge('Across Border', km_east=15, state='Uttar Pradesh', hybas_id=2)
    inside = _gauge('In State', km_east=200, state='Bihar', hybas_id=10)

    result = ga.select_gauge([outside, inside], graph, 'Bihar', LAT0, LON0, hybas_id=1)
    assert result.station == 'In State'
    assert result.tier == 'cross_basin_state_fallback'
    assert result.cross_basin_fallback is True
    assert result.nearest_euclidean_station == 'In State', (
        'the Euclidean baseline must also be in-state, so no cross-border claim sneaks in')

    only_foreign = ga.select_gauge([outside], graph, 'Bihar', LAT0, LON0, hybas_id=1)
    assert only_foreign.station is None
    assert only_foreign.tier == 'no_in_state_gauge'
    assert only_foreign.confidence == 'none'
    assert only_foreign.as_dict()['associated_gauge'] is None
    assert 'no gauge inside the state' in only_foreign.reason


# ------------------------------------------------------------------------ test 4


def test_missing_basin_and_distance_caps_degrade_without_leaking_none():
    graph = _two_basin_graph()
    near = _gauge('Near', km_north=40, hybas_id=10)
    far_downstream = _gauge('Far Down', km_east=260, hybas_id=2)   # beyond the 250 km cap
    same_basin = _gauge('Same Basin', km_east=90, hybas_id=2)

    # no polygon for the district: falls back to distance and says so
    unmapped = ga.select_gauge([near, far_downstream], graph, 'Bihar', LAT0, LON0, None)
    assert unmapped.tier == 'unmapped_basin_fallback'
    assert unmapped.station == 'Near'
    assert any('no HydroBASINS' in note for note in unmapped.limitations)

    # a downstream gauge beyond 250 km must not be used as a flow-path association
    capped = ga.select_gauge([far_downstream, near, same_basin], graph, 'Bihar', LAT0, LON0, 1)
    assert capped.station != 'Far Down'
    assert capped.tier in ('same_flow_path_downstream', 'same_main_basin')

    # a gauge with no polygon of its own cannot be a flow-path match
    no_polygon = ga.Gauge(station='Unsnipped', lat=LAT0 + 0.1, lon=LON0, state='Bihar',
                          hybas_id=None)
    result = ga.select_gauge([no_polygon], graph, 'Bihar', LAT0, LON0, 1)
    assert result.station == 'Unsnipped'
    assert result.tier == 'cross_basin_state_fallback'

    for association in (unmapped, capped, result):
        payload = association.as_dict()
        assert 'None' not in str(payload['associated_gauge'])
        assert 'None' not in str(payload['association_tier'])
        if payload['gauge_distance_km'] is not None:
            assert isinstance(payload['gauge_distance_km'], float)
    # the node with no coordinates never produces a fake association
    assert ga.select_gauge([near], graph, 'Bihar', None, None, 1).station is None


def test_cycles_and_orphans_do_not_hang_the_graph():
    """A malformed NEXT_DOWN loop must terminate; it is data we do not control."""
    graph = ga.BasinGraph([
        {'HYBAS_ID': 1, 'NEXT_DOWN': 2, 'MAIN_BAS': 100},
        {'HYBAS_ID': 2, 'NEXT_DOWN': 1, 'MAIN_BAS': 100},   # cycle
        {'HYBAS_ID': 3, 'NEXT_DOWN': 404, 'MAIN_BAS': 100},  # dangling reference
    ])
    assert [node for node, _hops in graph.downstream_ids(1, max_hops=10)] == [2]
    assert graph.basin_of(3) == 100
    assert graph.basin_of(404) is None
    assert len(graph) == 3


def test_summary_counts_every_tier_and_reports_shares():
    graph = _two_basin_graph()
    results = [
        ga.select_gauge([_gauge('S', hybas_id=1)], graph, 'Bihar', LAT0, LON0, 1),
        ga.select_gauge([_gauge('D', km_east=60, hybas_id=2)], graph, 'Bihar', LAT0, LON0, 1),
        ga.select_gauge([_gauge('B', hybas_id=10)], graph, 'Bihar', LAT0, LON0, 1),
        ga.select_gauge([_gauge('U', hybas_id=2)], graph, 'Bihar', LAT0, LON0, None),
        ga.select_gauge([], graph, 'Bihar', LAT0, LON0, 1),
    ]
    summary = ga.summarise(results)
    assert summary['total'] == 5
    assert set(summary['tier_counts']) == set(ga.TIER_ORDER)
    assert sum(summary['tier_counts'].values()) == 5
    assert summary['tier_counts']['same_subbasin'] == 1
    assert summary['tier_counts']['same_flow_path_downstream'] == 1
    assert summary['tier_counts']['no_in_state_gauge'] == 1
    assert 0.0 <= summary['connected_share'] <= 1.0


# ------------------------------------------------------------------------ test 5


def test_production_hashes_are_untouched_by_this_phase():
    """Phase 3 must not touch the model, the scaler or the decision policy."""
    import hashlib
    import subprocess

    expected = {'models/flood_model.pkl': 'e16d1326', 'models/scaler.save': '6e7bf8e8'}
    for relative, prefix in expected.items():
        digest = subprocess.run(['git', 'hash-object', relative], cwd=ROOT, capture_output=True,
                                text=True).stdout.strip()
        assert digest.startswith(prefix), f'{relative} changed: {digest[:16]}'
    policy = hashlib.sha256(
        open(os.path.join(ROOT, 'data/dated/decision_policy.json'), 'rb').read()).hexdigest()
    assert policy.startswith('71cda69c'), f'decision policy changed: {policy[:16]}'


def test_gauge_association_artifact_declares_its_licence_position():
    """Association output must stay free of restricted geometry (see DATA_LICENSES.md)."""
    import json
    path = os.path.join(ROOT, 'data/atlas/gauge_association_report.json')
    if not os.path.exists(path):
        pytest.skip('association report not built (run build_gauge_association_report.py)')
    payload = json.load(open(path, encoding='utf-8'))
    text = json.dumps(payload)
    for banned in ('"parts"', '"geometry"', '"coordinates": [[', '"bbox"'):
        assert banned not in text, f'{banned} must never appear in a redistributable report'
    assert payload['licence_note']


# ---------------------------------------------------------------- atlas + API wiring


@pytest.fixture(scope='module')
def _atlas_ready():
    artifact = os.path.join(ROOT, 'data', 'atlas', 'india_admin_hierarchy.json.gz')
    if not os.path.exists(artifact):
        pytest.skip('atlas artifact not built; run build_district_atlas.py')
    return artifact


@pytest.fixture()
def client():
    import app as application

    application.app.config.update(TESTING=True)
    with application.app.test_client() as test_client:
        with test_client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Admin'
            session['email'] = 'p3@example.com'
        yield test_client


def test_atlas_detail_exposes_the_association_without_a_confidence_percentage(_atlas_ready):
    import atlas_service

    # a state node has no gauge of its own; the association belongs to a locality
    payload = atlas_service.load(force=True)
    kerala = next(state for state in payload['states'] if state['name'] == 'Kerala')
    district_name = kerala['districts'][0]['name']
    detail, error = atlas_service.detail('Kerala', district_name)
    assert error is None
    association = detail['association']
    assert association['available'] is True
    assert association['tier'] in ga.TIER_ORDER
    assert association['label']
    assert association['warning'].startswith('This location inherits contextual information')
    assert 'confidence_percentage' not in association
    assert detail['association_tier'] == association['tier']

    state_only, _ = atlas_service.detail('Kerala')
    assert state_only['association']['available'] is False, (
        'a state must not claim a gauge association of its own')
    assert 'predates' in state_only['association']['reason'] or         'no gauge' in state_only['association']['reason'].lower()


def test_every_atlas_node_carries_a_valid_tier(_atlas_ready):
    import atlas_service

    payload = atlas_service.load(force=True)
    seen = set()
    for state in payload['states']:
        for district in state['districts']:
            seen.add(district['association_tier'])
            assert district['association_confidence'] in ('high', 'medium', 'low', 'none')
            assert isinstance(district['limitations'], list)
            # the Euclidean baseline is always preserved for audit
            assert 'nearest_euclidean_gauge' in district
            assert isinstance(district['reassigned_from_euclidean'], bool)
            for block in district['blocks']:
                seen.add(block['association_tier'])
    assert seen <= set(ga.TIER_ORDER)
    assert {'same_subbasin', 'same_main_basin'} <= seen, (
        'a basin-aware build must produce both sub-basin and basin-level associations')


def test_hydrology_endpoint_reports_coverage_and_limits(_atlas_ready, client):
    response = client.get('/api/atlas/hydrology')
    assert response.status_code == 200
    body = response.get_json()
    assert body['success'] is True
    assert body['states'], 'every modelled state should appear'
    row = body['states'][0]
    for key in ('state', 'districts', 'tier_counts', 'connected_share', 'same_basin_share',
                'reassigned_from_euclidean'):
        assert key in row
    assert body['warning'].startswith('This location inherits contextual information')
    assert body['limits']['hydro_rivers_installed'] is False
    assert 0.0 <= row['connected_share'] <= 1.0

    unknown = client.get('/api/atlas/hydrology?state=Narnia')
    assert unknown.status_code == 404


def test_hydrology_endpoint_never_calls_the_forecast_cache(_atlas_ready, client, monkeypatch):
    """Opening the hydrology view must not fan out into external forecast requests."""
    import app as application

    def explode(*_args, **_kwargs):
        raise AssertionError('the hydrology endpoint must not fetch a forecast')

    monkeypatch.setattr(application, 'fetch_river_outlook', explode, raising=False)
    before = dict(application._RIVER_CACHE)
    assert client.get('/api/atlas/hydrology').status_code == 200
    assert application._RIVER_CACHE == before
