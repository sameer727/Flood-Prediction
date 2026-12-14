"""Region profiles: choosing a state must change the inputs and the prediction."""
import unittest

import app as application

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
        self.assertGreater(profiles['Kerala']['Seasonal_Rainfall'],
                           profiles['Rajasthan']['Seasonal_Rainfall'])
        self.assertGreater(profiles['Kerala']['Soil_Moisture'],
                           profiles['Rajasthan']['Soil_Moisture'])
        self.assertLess(profiles['Kerala']['Drainage_Capacity'],
                        profiles['Rajasthan']['Drainage_Capacity'])

    def test_location_changes_the_prediction(self):
        client = self.signed_in()
        results = {}
        for state in ('Assam', 'Rajasthan'):
            payload = dict(application.STATE_CLIMATE_PROFILES[state], State=state, log_run=False)
            response = client.post('/api/predict', json=payload)
            self.assertEqual(response.status_code, 200)
            results[state] = response.get_json()
        self.assertGreater(results['Assam']['probability'], results['Rajasthan']['probability'])
        self.assertEqual(results['Assam']['prediction'], 1)
        self.assertEqual(results['Rajasthan']['prediction'], 0)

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


if __name__ == '__main__':
    unittest.main()
