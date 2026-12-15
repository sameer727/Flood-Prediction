"""Region profiles: choosing a state must change the inputs and the prediction."""
import pytest
import unittest

import app as application

pytestmark = pytest.mark.usefixtures("seeded_database")


FEATURE_KEYS = [
    'Annual_Rainfall', 'Seasonal_Rainfall', 'Cloud_Cover', 'Humidity', 'Temperature',
    'River_Water_Level', 'Drainage_Capacity', 'Water_Flow', 'Reservoir_Level', 'Soil_Moisture',
]


class StateProfileTests(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()

    def signed_in(self):
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Normal User'
        return self.client

    def test_profiles_require_login(self):
        self.assertEqual(self.client.get('/api/state-profiles').status_code, 401)

    def test_every_supported_state_has_a_complete_profile(self):
        response = self.signed_in().get('/api/state-profiles').get_json()
        self.assertTrue(response['success'])
        profiles = response['profiles']
        self.assertEqual(sorted(profiles), sorted(application.STATES))
        for state, profile in profiles.items():
            with self.subTest(state=state):
                self.assertEqual(sorted(profile), sorted(FEATURE_KEYS))
                for key, (low, high) in application.INPUT_BOUNDS.items():
                    self.assertGreaterEqual(profile[key], low)
                    self.assertLessEqual(profile[key], high)

    def test_wet_and_dry_states_get_different_inputs(self):
        profiles = application.STATE_CLIMATE_PROFILES
        seasonal = [profile['Seasonal_Rainfall'] for profile in profiles.values()]
        self.assertGreater(max(seasonal), 3 * min(seasonal),
                           'state profiles are too uniform to drive different predictions')
        vectors = {tuple(round(profile[key], 2) for key in FEATURE_KEYS)
                   for profile in profiles.values()}
        self.assertGreaterEqual(len(vectors), 15, 'state profiles are near-duplicates')

    def test_every_profile_passes_the_endpoint_validation(self):
        for state, profile in application.STATE_CLIMATE_PROFILES.items():
            with self.subTest(state=state):
                parsed, location = application._parse_prediction_inputs(
                    dict(profile, State=state))[:2]
                self.assertEqual(location, state)
                self.assertEqual(sorted(parsed), sorted(FEATURE_KEYS))

    def test_location_changes_the_prediction(self):
        client = self.signed_in()
        results = {}
        for state in ('Assam', 'Rajasthan'):
            payload = dict(application.STATE_CLIMATE_PROFILES[state], State=state, log_run=False)
            response = client.post('/api/predict', json=payload)
            self.assertEqual(response.status_code, 200, response.get_json())
            results[state] = response.get_json()
        self.assertGreater(results['Assam']['probability'],
                           results['Rajasthan']['probability'] + 10,
                           'a monsoon state and a desert state must not score alike')
        # Both are stressed-day profiles, so the desert one may still read "watch";
        # what must not happen is the two landing in the same band with the same score.
        self.assertEqual(results['Assam']['risk_band'], 'warn')
        self.assertIn(results['Rajasthan']['risk_band'], ('normal', 'watch'))
        self.assertNotEqual(results['Assam']['probability'], results['Rajasthan']['probability'])

    def test_response_states_that_the_model_has_no_location_input(self):
        client = self.signed_in()
        shared = dict(application.STATE_CLIMATE_PROFILES['Assam'])
        first = client.post('/api/predict', json=dict(shared, State='Assam', log_run=False)).get_json()
        second = client.post('/api/predict', json=dict(shared, State='Kerala', log_run=False)).get_json()
        self.assertFalse(first['model_uses_location'])
        # Same numbers, different state: the model is expected to return the same score.
        self.assertEqual(first['probability'], second['probability'])

    def test_profile_driven_scores_are_not_all_identical(self):
        client = self.signed_in()
        probabilities = set()
        for state in ('Kerala', 'Assam', 'West Bengal', 'Maharashtra', 'Rajasthan'):
            payload = dict(application.STATE_CLIMATE_PROFILES[state], State=state, log_run=False)
            probabilities.add(client.post('/api/predict', json=payload).get_json()['probability'])
        self.assertGreaterEqual(len(probabilities), 4,
                                'distinct regions must not collapse to a single probability')


class ProbabilitySpreadTests(unittest.TestCase):
    """A model that answers the same thing everywhere is useless, whatever its AUC.

    The synthetic training data produced a near step function: 23 of 30 states
    scored between 2.2% and 3.5%. This test fails if that comes back.
    """

    def setUp(self):
        self.client = application.app.test_client()
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Normal User'

    def profile_probabilities(self):
        scores = {}
        for state in application.STATES:
            payload = dict(application.STATE_CLIMATE_PROFILES[state], State=state, log_run=False)
            response = self.client.post('/api/predict', json=payload)
            self.assertEqual(response.status_code, 200)
            scores[state] = response.get_json()['probability']
        return scores

    def test_regions_produce_a_graded_range_of_probabilities(self):
        scores = self.profile_probabilities()
        values = sorted(scores.values())
        self.assertGreaterEqual(len(set(values)), 12, 'too few distinct probabilities')
        self.assertLess(values[0], 10.0, 'driest region should be low')
        self.assertGreater(values[-1], 60.0, 'wettest region should be high')
        middling = [value for value in values if 5.0 < value < 90.0]
        self.assertGreaterEqual(len(middling), 5,
                                'middle band collapsed: %s' % values)

    def test_identical_inputs_still_give_identical_scores(self):
        shared = dict(application.STATE_CLIMATE_PROFILES['Bihar'])
        first = self.client.post('/api/predict',
                                 json=dict(shared, State='Bihar', log_run=False)).get_json()
        second = self.client.post('/api/predict',
                                  json=dict(shared, State='Bihar', log_run=False)).get_json()
        self.assertEqual(first['probability'], second['probability'])


if __name__ == '__main__':
    unittest.main()
