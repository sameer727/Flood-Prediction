"""Model dashboard tests: live artifacts, no hardcoded or synthetic-era numbers.

The dashboard renders one payload built from committed artifacts. These tests pin that
contract: the API schema, that every state appears with the policy values actually in
`decision_policy.json`, that the conformal coverage is shown honestly (empirical next to
nominal), and that a missing optional artifact degrades instead of raising a 500.
"""
from __future__ import annotations

import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-dashboard-tests')
os.environ['RATE_LIMIT_DISABLED'] = '1'

import app as application
import model_transparency

pytestmark = pytest.mark.usefixtures("seeded_database")


POLICY = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')


@pytest.fixture()
def client():
    application.app.config.update(TESTING=True)
    with application.app.test_client() as test_client:
        with test_client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Admin'
            session['email'] = 'dashboard@example.com'
        yield test_client


def _payload():
    return model_transparency.build_payload()


def test_api_requires_login():
    application.app.config.update(TESTING=True)
    with application.app.test_client() as anonymous:
        assert anonymous.get('/api/model-transparency').status_code == 401


def test_api_returns_the_full_schema(client):
    response = client.get('/api/model-transparency')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['success'] is True
    for key in ('model', 'yardsticks', 'calibration', 'states', 'freshness', 'caveats',
                'sources', 'missing_artifacts'):
        assert key in payload, key
    for key in ('gfd_2018', 'holdout', 'canonical'):
        assert key in payload['yardsticks'], key
    for key in ('bins', 'brier', 'ece', 'conformal'):
        assert key in payload['calibration'], key
    for key in ('states_mapped', 'states_total', 'gauges_total', 'upstream', 'reservoir'):
        assert key in payload['freshness'], key


def test_values_match_the_committed_policy():
    payload = _payload()
    with open(POLICY, encoding='utf-8') as handle:
        policy = json.load(handle)
    holdout = policy['holdout']
    served = payload['yardsticks']['holdout']
    assert served['f2'] == holdout['at_cutoff']['f2']
    assert served['brier'] == holdout['at_cutoff']['brier']
    assert served['missed_flood_rate'] == holdout['at_cutoff']['missed_flood_rate']
    assert served['window'] == holdout['window']
    # conformal: nominal and empirical must both be present and distinct
    assert served['conformal_nominal'] == policy['conformal']['coverage']
    assert served['conformal_empirical'] == holdout['conformal_empirical_coverage']
    assert served['conformal_half_width'] == policy['conformal']['half_width']


def test_every_state_is_listed_with_its_policy_row():
    payload = _payload()
    with open(POLICY, encoding='utf-8') as handle:
        policy = json.load(handle)
    with open(PROFILES, encoding='utf-8') as handle:
        profiles = json.load(handle)

    states = {row['state']: row for row in payload['states']}
    assert len(states) == len(profiles['references']) == 30
    for state, reference in profiles['references'].items():
        assert state in states, state
        assert states[state]['gauge'] == reference.get('station')
        entry = (policy.get('states') or {}).get(state)
        if entry:
            assert states[state]['cost_cutoff'] == entry['cost_cutoff']
            assert states[state]['f2_cutoff'] == entry['f2_cutoff']
            assert states[state]['validation_positives'] == entry.get('flood_days')


def test_cutoff_cap_is_badged_with_its_reason():
    payload = _payload()
    capped = [row for row in payload['states'] if row['cutoff_capped']]
    assert capped, 'the 0.50 safety cap should be visible where it fired'
    for row in capped:
        assert row['fitted_cutoff'] is not None and row['fitted_cutoff'] > 0.5
        assert row['cost_cutoff'] <= 0.5
        assert 'fallback' in (row['cutoff_source'] or '')


def test_upstream_and_reservoir_counts_come_from_disk():
    payload = _payload()
    upstream = payload['freshness']['upstream']
    parts = len([name for name in os.listdir(os.path.join(
        ROOT, 'data', 'dated', 'upstream_rain_parts')) if name.endswith('.csv')])
    assert upstream['gauges_with_parts'] == parts
    assert upstream['cells_missing'] == max(upstream['cells_needed']
                                            - upstream['cells_cached'], 0)
    assert upstream['complete'] == (upstream['cells_cached'] == upstream['cells_needed'])
    reservoir = payload['freshness']['reservoir']
    assert reservoir['live_feeds'] == 0
    assert reservoir['manual_contract'] is True


def test_reliability_bins_are_measured_not_invented():
    payload = _payload()
    bins = payload['calibration']['bins']
    assert bins, 'run build_calibration_view.py'
    for row in bins:
        assert set(row) >= {'low', 'high', 'count', 'predicted', 'observed'}
        if row['count']:
            assert 0.0 <= row['observed'] <= 1.0
            assert 0.0 <= row['predicted'] <= 1.0
    total = sum(row['count'] for row in bins)
    assert total == payload['calibration']['rows']


def test_corrupt_artifact_is_reported_not_crashed(client, monkeypatch, tmp_path):
    broken = tmp_path / 'policy.json'
    broken.write_text('{not json', encoding='utf-8')
    monkeypatch.setitem(model_transparency.PATHS, 'policy', str(broken))
    response = client.get('/api/model-transparency')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['yardsticks']['holdout']['available'] is False
    assert payload['states'], 'states still render from state_profiles.json'


def test_upstream_context_badge_ships_in_the_predict_ui():
    template = open(os.path.join(ROOT, 'templates', 'index.html'), encoding='utf-8').read()
    script = open(os.path.join(ROOT, 'static', 'js', 'main.js'), encoding='utf-8').read()
    assert 'id="upstream-context"' in template
    assert "data.upstream_context" in script
    assert 'local_only' in script
    assert 'Basin upstream' in script


def test_admin_dashboard_labels_the_splits(client):
    """95.13% and 97.02% are both real but from different splits; the page must say so."""
    html = client.get('/model-dashboard').get_data(as_text=True)
    assert 'out-of-time test split' in html, 'headline must name its split'
    assert 'validation' in html, 'the comparison table must name its split'
    assert '1,000,000' not in html, 'the invented dataset size must stay gone'
    # the two numbers the admin sees must be the artifact's own
    assert '95.13%' in html and '97.02%' in html
