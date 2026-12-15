"""End-to-end flows over a temporary database: the paths a real user walks."""
import os
import sqlite3
import unittest
import tempfile
from unittest.mock import patch

import app as application
import db as database
import db_setup

REGISTRATION = {
    'User_Name': 'E2E Officer',
    'Email': 'e2e@example.com',
    'Password': 'Monsoon2026',
    'Role': 'Meteorologist',
    'Organization': 'State Flood Cell',
}

PREDICT_FORM = {
    'Annual_Rainfall': '2400', 'Seasonal_Rainfall': '2100', 'Cloud_Cover': '85',
    'Humidity': '88', 'Temperature': '27', 'River_Water_Level': '9.4',
    'Drainage_Capacity': '40', 'Water_Flow': '31000', 'Reservoir_Level': '92',
    'Soil_Moisture': '88',
}


class E2ETestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = os.path.join(self.tmp.name, 'e2e.db')
        connection = sqlite3.connect(self.db_path)
        db_setup.create_schema(connection)
        connection.commit()
        connection.close()
        self._original_path = database.DATABASE_PATH
        self._original_pg = database.IS_POSTGRES
        database.DATABASE_PATH = self.db_path
        database.IS_POSTGRES = False
        database.ensure_schema()
        self.client = application.app.test_client()
        with application._RATE_LOCK:
            application._RATE_BUCKETS.clear()

    def tearDown(self):
        database.DATABASE_PATH = self._original_path
        database.IS_POSTGRES = self._original_pg
        with application._RATE_LOCK:
            application._RATE_BUCKETS.clear()
        self.tmp.cleanup()

    def register_and_login(self, role='Meteorologist', name='E2E Officer'):
        registration = dict(REGISTRATION, Role=role, User_Name=name)
        self.client.post('/register', data=registration)
        login = self.client.post('/login', data={
            'Email': registration['Email'], 'Password': registration['Password']})
        self.assertEqual(login.status_code, 302, 'login should succeed')
        return login

    def query_one(self, sql, params=()):
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(sql, params).fetchone()
        finally:
            connection.close()


class FullUserJourneyTests(E2ETestCase):
    def test_register_login_predict_history_logout(self):
        self.register_and_login()
        self.assertEqual(self.client.get('/dashboard').status_code, 200)
        result = self.client.post('/predict_submit', data=dict(
            PREDICT_FORM, State='17.7397°N, 83.3134°E'), follow_redirects=True)
        self.assertEqual(result.status_code, 200, 'a map-picked coordinate must predict')
        row = self.query_one(
            'SELECT w.Location FROM predictions p '
            'JOIN weather_data w ON w.Weather_Data_ID = p.Weather_Data_ID '
            'ORDER BY p.Prediction_ID DESC LIMIT 1')
        self.assertIsNotNone(row, 'the run should be logged')
        self.assertEqual(row['Location'], 'Andhra Pradesh',
                         'coordinates should be logged as the resolved state')
        history = self.client.get('/history')
        self.assertEqual(history.status_code, 200)
        self.assertIn('Andhra Pradesh', history.data.decode('utf-8', 'replace'))
        logout = self.client.get('/logout')
        self.assertEqual(logout.status_code, 302)
        self.assertEqual(self.client.get('/history').status_code, 302,
                         'history must require a session')

    def test_predict_form_rejects_out_of_bounds(self):
        self.register_and_login()
        bad = dict(PREDICT_FORM, Water_Flow='99999999')
        response = self.client.post('/predict_submit', data=bad, follow_redirects=True)
        self.assertIn('Please check the submitted values', response.data.decode('utf-8', 'replace'))

    def test_admin_pages_blocked_for_normal_role(self):
        self.register_and_login(role='Normal User')
        response = self.client.get('/manage-users')
        self.assertIn(response.status_code, (302, 403), 'normal users must not reach admin pages')


class SecurityBehaviourTests(E2ETestCase):
    def test_cross_origin_post_is_rejected(self):
        response = self.client.post('/api/predict', json=dict(
            PREDICT_FORM, State='Assam', Location=None),
            headers={'Origin': 'https://evil.example'})
        self.assertEqual(response.status_code, 403, 'foreign-origin posts must be refused')

    def test_sql_injection_in_the_state_field_is_inert(self):
        self.register_and_login()
        hostile = "Assam'; DROP TABLE users;--"
        response = self.client.post('/predict_submit', data=dict(PREDICT_FORM, State=hostile),
                                    follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(self.query_one('SELECT User_ID FROM users LIMIT 1'),
                             'the users table must survive an injection attempt')

    def test_stored_name_is_escaped_on_the_dashboard(self):
        self.register_and_login(name='<script>alert(1)</script>')
        html = self.client.get('/dashboard').data.decode('utf-8', 'replace')
        self.assertNotIn('<script>alert(1)</script>', html,
                         'user-controlled names must be escaped by the template')
        self.assertIn('&lt;script&gt;', html)


class ApiSurfaceTests(E2ETestCase):
    def test_state_profiles_and_data_status(self):
        self.register_and_login()
        profiles = self.client.get('/api/state-profiles')
        self.assertEqual(profiles.status_code, 200)
        self.assertIn('Assam', profiles.data.decode('utf-8', 'replace'))
        status = self.client.get('/api/data-status')
        self.assertEqual(status.status_code, 200)
        self.assertIn('sources', status.data.decode('utf-8', 'replace'))

    def test_reservoir_status_without_a_snapshot(self):
        self.register_and_login()
        body = self.client.get('/api/reservoir-status?lat=26.6&lon=92.8').get_json()
        self.assertTrue(body['success'])
        self.assertFalse(body['available'])
        self.assertIn('ingest_hint', body)

    def test_predict_api_validates_every_field(self):
        self.register_and_login()
        cases = [
            {key: value for key, value in PREDICT_FORM.items() if key != 'Humidity'},
            dict(PREDICT_FORM, Temperature='not-a-number'),
            dict(PREDICT_FORM, River_Water_Level='-99'),
        ]
        for case in cases:
            response = self.client.post('/api/predict', json=dict(case, State='Assam'))
            self.assertEqual(response.status_code, 400, case)
