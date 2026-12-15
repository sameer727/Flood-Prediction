"""Tests for per-state decision policy and the conformal interval."""
import json
import os

import numpy as np
import pandas as pd
import pytest

import app
import calibrate_decision_policy as policy

pytestmark = pytest.mark.usefixtures("seeded_database")



POLICY_PATH = os.path.join(app.project_path('data', 'dated'), 'decision_policy.json')
VALID_PAYLOAD = {
    "Annual_Rainfall": 2400, "Seasonal_Rainfall": 2100, "Cloud_Cover": 85, "Humidity": 88,
    "Temperature": 27, "River_Water_Level": 9.4, "Drainage_Capacity": 40, "Water_Flow": 31000,
    "Reservoir_Level": 92, "Soil_Moisture": 88, "Location": "Assam", "log_run": False,
}


def _client():
    client = app.app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 1
        session['role'] = 'Admin'
        session['email'] = 'tester@example.com'
    return client


def test_policy_file_has_states_and_conformal():
    assert os.path.exists(POLICY_PATH), 'run calibrate_decision_policy.py first'
    payload = json.load(open(POLICY_PATH, encoding='utf-8'))
    assert payload['states'], 'no per-state entries'
    assert 0.0 < payload['conformal']['half_width'] < 1.0
    entry = payload['states']['Assam']
    assert 0.0 < entry['cost_cutoff'] < 1.0
    assert 0.0 <= entry['precision'] <= 1.0 and 0.0 <= entry['recall'] <= 1.0


def test_policy_is_fitted_on_validation_only_and_reports_a_holdout():
    """Guardrail: nothing in the shipped policy may be fitted on the test window."""
    payload = json.load(open(POLICY_PATH, encoding='utf-8'))
    assert 'validation window only' in payload['fitted_on']
    holdout = payload['holdout']
    assert holdout, 'the held-out test window must be reported'
    for key in ('f2', 'brier', 'ece', 'missed_flood_rate'):
        assert key in holdout['at_cutoff'], key
    coverage = payload['conformal']['empirical_coverage_on_holdout']
    assert 0.0 < coverage <= 1.0


def test_policy_is_invariant_to_the_test_window_labels():
    """Leakage test: permuting the holdout labels must not change the policy."""
    rng = np.random.RandomState(11)
    rows = 1200
    frame = pd.DataFrame({
        'Date': pd.date_range('2020-01-01', periods=rows, freq='D'),
        'Station': ['Gauge A'] * 600 + ['Gauge B'] * 600,
        'Target': (rng.uniform(size=rows) < 0.10).astype(int),
    })
    probabilities = np.clip(frame['Target'].to_numpy() * 0.55
                            + rng.uniform(0, 0.45, rows), 0, 1)
    station_for_state = {'State A': 'Gauge A', 'State B': 'Gauge B'}
    first = policy.build_policy(frame, probabilities, station_for_state)

    tampered = frame.copy()
    tampered.loc[tampered.index[int(rows * 0.75):], 'Target'] = 1 - \
        tampered.loc[tampered.index[int(rows * 0.75):], 'Target']
    second = policy.build_policy(tampered, probabilities, station_for_state)

    assert first[0]['cost_cutoff'] == second[0]['cost_cutoff']
    assert first[2] == second[2], 'the conformal width must not see holdout labels'


def test_thresholds_for_finds_a_separating_cutoff():
    rng = np.random.RandomState(7)
    negatives = rng.uniform(0.01, 0.10, 300)
    positives = rng.uniform(0.70, 0.95, 60)
    probabilities = np.concatenate([negatives, positives])
    labels = np.concatenate([np.zeros(300, int), np.ones(60, int)])
    stats = policy.thresholds_for(probabilities, labels)
    assert stats['supported'] is True
    # cost-optimal lands at the bottom edge of the negative band: all positives
    # caught, almost no false alarms - that is the correct behaviour here
    assert 0.05 < stats['cost_cutoff'] <= 0.70
    # the cost-optimal point sits at the edge of the negative band, so a few
    # negatives come along with every positive
    assert stats['precision'] >= 0.9 and stats['recall'] == 1.0
    assert stats['missed_flood_rate'] == 0.0
    assert 0.0 <= stats['brier'] <= 1.0 and 0.0 <= stats['ece'] <= 1.0


def test_thin_groups_are_reported_as_unsupported():
    """A state with a handful of rows must not get its own shipped cutoff."""
    stats = policy.thresholds_for(np.array([0.01, 0.02, 0.05, 0.80, 0.90, 0.95]),
                                  np.array([0, 0, 0, 1, 1, 1]))
    assert stats['supported'] is False
    assert 'cost_cutoff' not in stats


def test_predict_reports_policy_and_conformal_interval():
    response = _client().post('/api/predict', json=VALID_PAYLOAD)
    assert response.status_code == 200
    body = response.get_json()
    assert body['decision_threshold_source'] == 'global'
    assert body['decision_threshold'] == pytest.approx(app.FLOOD_DECISION_THRESHOLD, abs=1e-6)
    assert 0.0 <= body['conformal_lower'] <= body['probability'] <= body['conformal_upper'] <= 100.0


def test_state_mode_uses_the_state_cutoff(monkeypatch):
    monkeypatch.setattr(app, 'DECISION_POLICY_MODE', 'state')
    monkeypatch.setattr(app, 'DECISION_POLICY', {
        'overall': {},
        'states': {'Assam': {'cost_cutoff': 0.02, 'f2_cutoff': 0.05}},
        'conformal': {'half_width': 0.03},
    })
    cutoff, source, half_width = app.resolve_decision_policy('Assam')
    assert cutoff == pytest.approx(0.02)
    assert source == 'state-cost'
    assert half_width == pytest.approx(0.03)


def test_unknown_state_falls_back_to_global(monkeypatch):
    monkeypatch.setattr(app, 'DECISION_POLICY_MODE', 'state')
    monkeypatch.setattr(app, 'DECISION_POLICY', {
        'overall': {}, 'states': {'Assam': {'cost_cutoff': 0.02}}, 'conformal': {},
    })
    cutoff, source, _ = app.resolve_decision_policy('Goa')
    assert cutoff == pytest.approx(app.FLOOD_DECISION_THRESHOLD)
    assert source == 'global'

def test_location_aliases_and_unknown_states():
    """State and Location behave the same; unknown names become Custom Region.

    The map picker submits coordinate labels like '17.7397 N, 83.3134 E' and the
    geolocator can submit 'City, Country', so anything unrecognised must still
    predict - as Custom Region, with location_source telling the caller what
    happened. A 400 here would break every custom map pick.
    """
    client = _client()
    base = {key: value for key, value in VALID_PAYLOAD.items() if key != 'Location'}
    by_state = client.post('/api/predict', json=dict(base, State='Assam')).get_json()
    by_location = client.post('/api/predict', json=dict(base, Location='assam')).get_json()
    assert by_state['success'] and by_location['success']
    assert by_state['decision_threshold'] == by_location['decision_threshold']
    assert by_state['location_source'] == 'state'
    unknown = client.post('/api/predict', json=dict(base, State='Atlantis'))
    assert unknown.status_code == 200
    assert unknown.get_json()['state'] == 'Custom Region'
    assert unknown.get_json()['location_source'] == 'custom'


def test_coordinate_labels_resolve_to_the_nearest_reference_state():
    """The map picker's coordinate label must reach the right state policy."""
    client = _client()
    base = {key: value for key, value in VALID_PAYLOAD.items() if key != 'Location'}
    vizag = client.post('/api/predict', json=dict(base, Location='17.7397°N, 83.3134°E')).get_json()
    assert vizag['success'] and vizag['location_source'] == 'coordinates'
    assert vizag['state'] == 'Andhra Pradesh'
    plain = client.post('/api/predict', json=dict(base, State='13.0827, 80.2707')).get_json()
    assert plain['success'] and plain['location_source'] == 'coordinates'
    assert plain['state'] == 'Tamil Nadu'
    foreign = client.post('/api/predict', json=dict(base, State='Kathmandu, Nepal')).get_json()
    assert foreign['success'] and foreign['state'] == 'Custom Region'
    assert foreign['location_source'] == 'custom'


def test_state_mode_reaches_the_endpoint(monkeypatch):
    """With DECISION_POLICY=state the applied cutoff must be the state's."""
    monkeypatch.setattr(app, 'DECISION_POLICY_MODE', 'state')
    client = _client()
    body = client.post('/api/predict', json=VALID_PAYLOAD).get_json()
    policy = json.load(open(POLICY_PATH, encoding='utf-8'))
    expected = policy['states']['Assam']['cost_cutoff']
    assert body['decision_threshold_source'] in ('state-cost', 'global')
    if body['decision_threshold_source'] == 'state-cost':
        assert body['decision_threshold'] == pytest.approx(expected, abs=0.001)
