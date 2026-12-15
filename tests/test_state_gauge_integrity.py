"""Station-to-state integrity: no state may be represented by a cross-border gauge.

The rule these tests pin down:

* a ``supported`` state in ``state_profiles.json`` must reference a gauge whose
  ground-truth state (``data/dated/station_states.csv``, from point-in-polygon against
  the India boundaries) is that same state - so never a neighbour's river, and never
  hundreds of km away in another basin;
* a state with no in-state gauge must be marked ``supported: false`` with a reason, must
  carry no cutoff in ``decision_policy.json``, must not accept alert subscriptions, and
  must not claim a gauge in the atlas.
"""
import csv
import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app as application
import db as database
import db_setup
import send_flood_alerts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILES = os.path.join(ROOT, 'data', 'dated', 'state_profiles.json')
POLICY = os.path.join(ROOT, 'data', 'dated', 'decision_policy.json')
STATION_STATES = os.path.join(ROOT, 'data', 'dated', 'station_states.csv')


def load_station_states():
    with open(STATION_STATES, encoding='utf-8') as handle:
        return {row['station']: row['state'] for row in csv.DictReader(handle)}


class StateGaugeIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(PROFILES, encoding='utf-8') as handle:
            cls.profiles = json.load(handle)
        with open(POLICY, encoding='utf-8') as handle:
            cls.policy = json.load(handle)
        cls.station_states = load_station_states()
        cls.references = cls.profiles['references']

    # ---------------------------------------------------------------- profiles

    def test_every_state_has_a_reference_entry(self):
        for state in self.profiles['profiles']:
            self.assertIn(state, self.references, f'{state} has no reference entry')

    def test_supported_states_use_a_gauge_inside_their_own_state(self):
        checked = 0
        for state, reference in self.references.items():
            if not reference.get('supported'):
                continue
            station = reference['station']
            self.assertIn(station, self.station_states,
                          f'{state} references unknown gauge {station}')
            actual = self.station_states[station]
            self.assertEqual(
                actual, state,
                f'{state} is represented by {station}, which sits in {actual} '
                f'({reference.get("distance_km")} km away) - cross-border proxies are banned')
            checked += 1
        self.assertGreaterEqual(checked, 20, 'expected most states to be covered')

    def test_unsupported_states_have_no_station_and_a_reason(self):
        """Task #5 closed the last six gaps, so probe the rule with a synthetic gap."""
        original = dict(application._STATE_PROFILE_REFERENCES)
        application._STATE_PROFILE_REFERENCES['Atlantis'] = {
            'supported': False, 'station': None,
            'reason': 'no gauge inside this state in the dataset',
            'nearest_unusable_state': 'Goa'}
        try:
            self.assertIsNone(application.state_gauge('Atlantis'),
                              'an uncovered state must not borrow a neighbour gauge')
            self.assertIn('no gauge', application.state_support_reason('Atlantis'))
            self.assertNotIn('Atlantis', application.supported_states())
        finally:
            application._STATE_PROFILE_REFERENCES.clear()
            application._STATE_PROFILE_REFERENCES.update(original)

        unsupported = {state: ref for state, ref in self.references.items()
                       if ref.get('supported') is False}
        for state, reference in unsupported.items():
            self.assertIsNone(reference.get('station'),
                              f'{state} must not fall back to a neighbour gauge')
            self.assertTrue(reference.get('reason'), f'{state} needs a reason')
            nearest = reference.get('nearest_unusable_state')
            if nearest:
                self.assertNotEqual(
                    nearest, state,
                    f'{state}: the "nearest unusable" gauge should be out of state')
        for state in ('Karnataka', 'Sikkim', 'Nagaland', 'Haryana', 'Rajasthan',
                      'West Bengal', 'Arunachal Pradesh'):
            self.assertTrue(self.references[state].get('supported'),
                            f'{state} is covered after the Task #5 gauge expansion')

    # ------------------------------------------------------------------ policy

    def test_policy_states_are_all_supported_and_unsupported_are_listed(self):
        unsupported = self.policy.get('unsupported_states') or {}
        for state in self.policy['states']:
            self.assertNotIn(state, unsupported,
                             f'{state} carries a cutoff while being marked unsupported')
            self.assertTrue(self.references[state].get('supported'),
                            f'{state} has a cutoff but an unsupported reference')
        profile_unsupported = {state for state, ref in self.references.items()
                               if ref.get('supported') is False}
        self.assertEqual(profile_unsupported, set(unsupported),
                         'profiles and policy must agree on which states are uncovered')
        for state, entry in unsupported.items():
            self.assertFalse(entry.get('supported', False))
            self.assertTrue(entry.get('reason'), f'{state} needs a reason in the policy')

    # ---------------------------------------------------------------- the app

    def test_supported_states_helper_matches_the_references(self):
        expected = {state for state, ref in self.references.items() if ref.get('supported')}
        self.assertEqual(application.supported_states(), expected)
        for state in expected:
            self.assertTrue(application.state_gauge(state), f'{state} should expose a gauge')
        for state in {state for state, ref in self.references.items()
                      if ref.get('supported') is False}:
            self.assertIsNone(application.state_gauge(state))
            self.assertIsNotNone(application.state_support_reason(state))

    def test_unsupported_state_cannot_subscribe_and_has_no_outlook(self):
        client = application.app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Admin'
            session['email'] = 'integrity@example.com'
        original = dict(application._STATE_PROFILE_REFERENCES)
        application._STATE_PROFILE_REFERENCES['Atlantis'] = {
            'supported': False, 'station': None,
            'reason': 'no gauge inside this state in the dataset'}
        try:
            response = client.post('/api/alerts/subscribe', json={'state': 'Atlantis',
                                                                 'min_band': 'watch'})
            self.assertEqual(response.status_code, 400)
            self.assertIn('Unknown state', response.get_json()['error'])
            band, reason = application.state_outlook_band('Atlantis')
            self.assertIsNone(band)
            self.assertIn('no gauge', reason)
        finally:
            application._STATE_PROFILE_REFERENCES.clear()
            application._STATE_PROFILE_REFERENCES.update(original)

    def test_atlas_marks_uncovered_states_without_coordinates(self):
        """Every state is covered now, so assert the rendering rules that keep it honest."""
        import html as html_module
        client = application.app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Admin'
            session['email'] = 'integrity@example.com'
        html = client.get('/atlas').data.decode('utf-8', 'replace')

        for state, reference in self.references.items():
            self.assertIn(html_module.escape(state), html)
            if reference.get('supported'):
                self.assertIn('Gauge: ' + reference['station'], html)
        # a state without coordinates must never render a literal "None" into data-lat,
        # which used to make the live-outlook loader silently skip that card
        self.assertNotIn('data-lat="None"', html)
        self.assertNotIn('data-lon="None"', html)

        # the fallback markup still ships for any future uncovered state
        template = io.open(os.path.join(ROOT, 'templates', 'atlas.html'),
                           encoding='utf-8').read()
        self.assertIn('No in-state gauge yet', template)
        self.assertIn('not covered', template)

class StaleSubscriptionCannotFireCrossBorderAlert(unittest.TestCase):
    """An old subscription row for an uncovered state must never email anyone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = os.path.join(self.tmp.name, 'alerts.db')
        connection = sqlite3.connect(self.db_path)
        db_setup.create_schema(connection)
        connection.commit()
        connection.close()
        self._original_path = database.DATABASE_PATH
        self._original_pg = database.IS_POSTGRES
        database.DATABASE_PATH = self.db_path
        database.IS_POSTGRES = False
        database.ensure_schema()

    def tearDown(self):
        database.DATABASE_PATH = self._original_path
        database.IS_POSTGRES = self._original_pg
        self.tmp.cleanup()

    def test_sender_skips_an_uncovered_state(self):
        connection = sqlite3.connect(self.db_path)
        connection.execute(
            "INSERT INTO users (User_Name, Email, Password, Role) VALUES (?,?,?,?)",
            ('Stale', 'stale@example.com', 'x', 'Normal User'))
        connection.execute(
            "INSERT INTO alert_subscriptions (User_ID, State, Min_Band) VALUES (1, ?, 'watch')",
            ('Sikkim',))
        connection.commit()
        connection.close()

        sent = []
        with patch.object(send_flood_alerts.mailer, 'send_email',
                          lambda to, subject, body: sent.append(to)):
            with patch.object(application, 'state_outlook_band',
                              lambda state: (None, 'no gauge for this state')):
                count, skipped = send_flood_alerts.run(today='2026-12-16')
        self.assertEqual(sent, [], 'an uncovered state must never send an alert')
        self.assertEqual(count, 0)
        self.assertGreaterEqual(skipped, 1)


if __name__ == '__main__':
    unittest.main()
