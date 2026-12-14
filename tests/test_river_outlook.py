"""River outlook: banding rules, auth, distance guard, caching, freshness page."""
import unittest
from unittest.mock import patch

import app as application


def fake_forecast(lat, lon, forecast_days=7):
    return {'daily': {
        'time': ['2026-12-14'] * 3,
        'river_discharge': [100.0, None, 40000.0],
    }}


class RiverOutlookTests(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Normal User'
        application._RIVER_CACHE.clear()

    def tearDown(self):
        application._RIVER_CACHE.clear()

    def test_banding_uses_each_gauges_own_history(self):
        gauge = {'discharge_p80': 1000.0, 'discharge_p95': 5000.0}
        self.assertEqual(application.band_for_discharge(500.0, gauge)[0], 'normal')
        self.assertEqual(application.band_for_discharge(1500.0, gauge)[0], 'watch')
        self.assertEqual(application.band_for_discharge(6000.0, gauge)[0], 'warn')

    def test_requires_login(self):
        self.assertEqual(
            application.app.test_client().get('/api/river-outlook?lat=26.2&lon=92.9').status_code,
            401)
        self.assertEqual(
            application.app.test_client().get('/api/data-status').status_code, 401)

    def test_invalid_coordinates_rejected(self):
        for query in ('lat=999&lon=0', 'lat=abc&lon=0', 'lat=nan&lon=0'):
            response = self.client.get(f'/api/river-outlook?{query}')
            self.assertEqual(response.status_code, 400, query)

    def test_no_gauge_within_range_returns_404(self):
        response = self.client.get('/api/river-outlook?lat=10.0&lon=10.0')
        self.assertEqual(response.status_code, 404)

    def test_outlook_bands_and_cache(self):
        with patch.object(application, 'fetch_river_forecast', side_effect=fake_forecast):
            first = self.client.get('/api/river-outlook?lat=26.2&lon=92.9').get_json()
            self.assertTrue(first['success'])
            self.assertEqual(first['gauge']['name'], 'Tezpur')
            bands = [day['band'] for day in first['days']]
            self.assertEqual(bands, ['normal', 'warn'])  # the None day is skipped
            self.assertEqual(first['cached'], False)

            second = self.client.get('/api/river-outlook?lat=26.2&lon=92.9').get_json()
            self.assertEqual(second['cached'], True, 'second call inside the TTL is cached')

    def test_forecast_service_failure_returns_502(self):
        with patch.object(application, 'fetch_river_forecast',
                          side_effect=OSError('upstream down')):
            response = self.client.get('/api/river-outlook?lat=26.2&lon=92.9')
            self.assertEqual(response.status_code, 502)

    def test_data_status_reports_freshness(self):
        payload = self.client.get('/api/data-status').get_json()
        self.assertTrue(payload['success'])
        sources = payload['sources']
        self.assertTrue(sources['model']['present'])
        self.assertGreater(sources['station_thresholds']['gauges'], 0)
        self.assertIn('river_forecast_cache', sources)


if __name__ == '__main__':
    unittest.main()
