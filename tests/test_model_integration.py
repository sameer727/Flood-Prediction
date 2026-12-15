"""Check saved model compatibility through the application's prediction endpoint."""
import pytest
import unittest

import numpy as np
import pandas as pd

import app as application
from train_improved import FEATURES

pytestmark = pytest.mark.usefixtures("seeded_database")



class ModelIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Normal User'
        self.samples = pd.read_csv('data/flood_dataset.csv', nrows=20)
        self.payload = {
            feature.replace(' ', '_'): float(self.samples.iloc[0][feature])
            for feature in FEATURES
        }
        self.payload.update(State='Custom Region', log_run=False)

    def _stored_prediction_count(self):
        import sqlite3
        connection = sqlite3.connect(application.DATABASE_PATH)
        try:
            return connection.execute('SELECT COUNT(*) FROM predictions').fetchone()[0]
        finally:
            connection.close()

    def test_api_matches_saved_model_for_complete_observations(self):
        samples = self.samples.dropna(subset=FEATURES)
        transformed = pd.DataFrame(application.scaler.transform(samples[FEATURES]), columns=FEATURES)
        probabilities = application.model.predict_proba(transformed)[:, 1]
        # log_run=False must never persist a prediction row.
        stored_before = self._stored_prediction_count()
        for (_, row), probability in zip(samples.iterrows(), probabilities):
            payload = dict(self.payload)
            payload.update({feature.replace(' ', '_'): float(row[feature]) for feature in FEATURES})
            response = self.client.post('/api/predict', json=payload)
            self.assertEqual(response.status_code, 200, response.get_json())
            result = response.get_json()
            self.assertTrue(result['success'])
            self.assertEqual(result['prediction'],
                             int(probability > application.FLOOD_DECISION_THRESHOLD))
            self.assertAlmostEqual(result['probability'], round(float(probability) * 100, 1))
        self.assertEqual(self._stored_prediction_count(), stored_before)

    def test_api_rejects_invalid_observations(self):
        for value in ['NaN', 'inf', -1, 101, None]:
            with self.subTest(value=value):
                response = self.client.post('/api/predict', json={**self.payload, 'Humidity': value})
                self.assertEqual(response.status_code, 400)

    def test_api_requires_login(self):
        client = application.app.test_client()
        self.assertEqual(client.post('/api/predict', json=self.payload).status_code, 401)

    def test_saved_preprocessor_handles_missing_training_features(self):
        samples = self.samples[FEATURES].copy()
        samples.loc[:, ['Humidity', 'Temperature']] = np.nan
        transformed = pd.DataFrame(application.scaler.transform(samples), columns=FEATURES)
        self.assertTrue(np.isfinite(transformed.to_numpy()).all())
        probabilities = application.model.predict_proba(transformed)
        self.assertTrue(np.isfinite(probabilities).all())
        np.testing.assert_allclose(probabilities.sum(axis=1), 1, atol=1e-6)


if __name__ == '__main__':
    unittest.main()
