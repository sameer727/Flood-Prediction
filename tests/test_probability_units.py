"""Probability unit and boundary regression tests (Phase 8).

The reported payload `probability: 1.5` with `decision_threshold: 0.12` is a *units* question, so
these tests pin the whole chain: raw probability in [0, 1] -> percentage for display -> strict
threshold comparison on the fraction -> conformal interval in percent.

The production model is never modified. Each case runs in its own subprocess with a stub model
that returns a chosen probability, which is the only way to test exact boundary values, and it
keeps the reloaded app module out of the parent test process (reloading it there leaks state into
the rate-limit tests).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

INFER_SCRIPT = """
    import json, os, sys
    import numpy as np

    os.environ['APP_ENV'] = 'development'
    os.environ['SECRET_KEY'] = 'probability-units-key-0123456789ab'
    os.environ['DATABASE_PATH'] = os.path.join(os.environ['CASE_DIR'], 'units.db')

    class StubModel:
        def __init__(self, probability):
            self.probability = float(probability)
        def predict_proba(self, _frame):
            return np.array([[1.0 - self.probability, self.probability]])

    class IdentityScaler:
        def transform(self, frame):
            return frame

    import app as application
    import db_setup

    application.model = StubModel(float(sys.argv[1]))
    application.scaler = IdentityScaler()
    inputs = {k: round(lo + (hi - lo) * 0.45, 4)
              for k, (lo, hi) in application.INPUT_BOUNDS.items()}
    prediction, percent, confidence = application._run_inference_and_log(
        inputs, 'Assam', 1, log_run=False, decision_threshold=float(sys.argv[2]))
    print(json.dumps({'prediction': prediction, 'probability': percent,
                      'fraction': percent / 100.0, 'confidence': confidence}))
"""

API_SCRIPT = """
    import json, os, sys
    import numpy as np

    os.environ['APP_ENV'] = 'development'
    os.environ['SECRET_KEY'] = 'probability-units-key-0123456789ab'
    os.environ['DATABASE_PATH'] = os.path.join(os.environ['CASE_DIR'], 'api.db')

    class StubModel:
        def __init__(self, probability):
            self.probability = float(probability)
        def predict_proba(self, _frame):
            return np.array([[1.0 - self.probability, self.probability]])

    class IdentityScaler:
        def transform(self, frame):
            return frame

    import app as application
    import db as database
    import db_setup

    application.model = StubModel(float(sys.argv[1]))
    application.scaler = IdentityScaler()

    connection = database.connect()
    db_setup.create_schema(connection)
    database.ensure_schema(connection)
    row = connection.execute('SELECT User_ID FROM users WHERE Email = ?',
                             ('units@example.com',)).fetchone()
    if row is None:
        connection.execute('INSERT INTO users (User_Name, Email, Password, Role, Email_Verified) '
                           'VALUES (?, ?, ?, ?, 1)',
                           ('Units QA', 'units@example.com', 'x', 'Admin'))
        connection.commit()
    user_id = connection.execute('SELECT User_ID FROM users WHERE Email = ?',
                                 ('units@example.com',)).fetchone()['User_ID']
    connection.close()

    payload = {k: round(lo + (hi - lo) * 0.45, 4)
               for k, (lo, hi) in application.INPUT_BOUNDS.items()}
    payload['State'] = 'Assam'
    payload['log_run'] = False

    application.app.config.update(TESTING=True)
    with application.app.test_client() as client:
        with client.session_transaction() as session:
            session['user_id'] = user_id
            session['role'] = 'Admin'
            session['email'] = 'units@example.com'
        response = client.post('/api/predict', json=payload)
    body = response.get_json() or {}
    keys = ('probability', 'probability_unit', 'probability_fraction', 'decision_threshold',
            'decision_threshold_unit', 'decision_threshold_percent', 'conformal_lower',
            'conformal_upper', 'conformal_unit', 'prediction', 'risk_band')
    print(json.dumps({'status': response.status_code,
                      **{key: body.get(key) for key in keys}}))
"""


def _run(script: str, *args: str, tmp_path) -> dict:
    environment = dict(os.environ)
    environment['CASE_DIR'] = str(tmp_path)
    environment.pop('DATABASE_URL', None)
    environment.pop('VERCEL', None)
    environment.pop('APP_ENV', None)
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(script), *args], cwd=ROOT,
                            capture_output=True, text=True, timeout=300, env=environment)
    assert result.returncode == 0, result.stderr[-1200:]
    return json.loads(result.stdout.strip().splitlines()[-1])


def _infer(tmp_path, probability: float, threshold: float = 0.12) -> dict:
    return _run(INFER_SCRIPT, str(probability), str(threshold), tmp_path=tmp_path)


def test_zero_probability_stays_zero(tmp_path):
    result = _infer(tmp_path, 0.0)
    assert result['probability'] == 0.0
    assert result['prediction'] == 0


def test_maximum_probability_is_one_hundred_percent(tmp_path):
    result = _infer(tmp_path, 1.0)
    assert result['probability'] == 100.0
    assert result['prediction'] == 1
    assert result['confidence'] == 'High'


def test_probability_is_a_percentage_not_a_fraction(tmp_path):
    result = _infer(tmp_path, 0.015)
    assert result['probability'] == pytest.approx(1.5), '0.015 must display as 1.5 (%)'
    assert result['fraction'] == pytest.approx(0.015)
    assert result['prediction'] == 0, '1.5% is far below the 12% threshold'


def test_threshold_boundary_is_strict(tmp_path):
    """`>` not `>=`: exactly at the cutoff must not raise a flood alert."""
    result = _infer(tmp_path, 0.12, threshold=0.12)
    assert result['prediction'] == 0, 'the policy compares fraction > threshold strictly'


def test_just_below_and_just_above_threshold(tmp_path):
    below = _infer(tmp_path, 0.1199, threshold=0.12)
    above = _infer(tmp_path, 0.1201, threshold=0.12)
    assert below['prediction'] == 0
    assert above['prediction'] == 1
    assert below['probability'] == pytest.approx(12.0, abs=0.05)
    assert above['probability'] == pytest.approx(12.0, abs=0.05)
    # identical display value, opposite classifications: the decision uses the fraction
    assert below['prediction'] != above['prediction']


def test_half_probability_is_fifty_percent(tmp_path):
    result = _infer(tmp_path, 0.5)
    assert result['probability'] == pytest.approx(50.0)
    assert result['prediction'] == 1
    assert result['confidence'] == 'Medium'


def test_api_payload_serialises_units_consistently(tmp_path):
    """The JSON contract: percent for display, fraction for the policy, both labelled."""
    body = _run(API_SCRIPT, '0.0234', tmp_path=tmp_path)
    assert body['status'] == 200
    assert body['probability_unit'] == 'percent'
    assert body['decision_threshold_unit'] == 'fraction'
    assert body['conformal_unit'] == 'percent'
    assert body['probability'] == pytest.approx(2.3, abs=0.05)
    assert body['probability_fraction'] == pytest.approx(body['probability'] / 100, abs=0.001)
    assert body['decision_threshold'] == pytest.approx(0.12, abs=0.001)
    assert body['decision_threshold_percent'] == pytest.approx(12.0, abs=0.1)
    assert 0.0 <= body['conformal_lower'] <= body['conformal_upper'] <= 100.0
    assert body['conformal_lower'] <= body['probability'] <= body['conformal_upper']
    assert body['prediction'] == int(body['probability_fraction'] > body['decision_threshold'])
    assert body['risk_band'] in ('normal', 'watch', 'warn')


def test_five_percent_is_not_read_as_high_risk(tmp_path):
    """A 5% probability must not be treated as the number 5.0."""
    low = _infer(tmp_path, 0.05)
    high = _infer(tmp_path, 0.75)
    assert low['prediction'] == 0 and high['prediction'] == 1
    assert low['probability'] == pytest.approx(5.0, abs=0.05)
    assert high['probability'] == pytest.approx(75.0, abs=0.05)
