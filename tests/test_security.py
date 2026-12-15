"""Security regression tests: CSRF guard, headers, input validation, throttling."""
import pytest
import unittest

import app as application

pytestmark = pytest.mark.usefixtures("seeded_database")



class SecurityHeaderTests(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()

    def test_security_headers_are_sent(self):
        response = self.client.get('/')
        self.assertEqual(response.headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(response.headers.get('X-Frame-Options'), 'SAMEORIGIN')
        self.assertIn("default-src 'self'", response.headers.get('Content-Security-Policy', ''))
        self.assertIsNotNone(response.headers.get('Permissions-Policy'))

    def test_authenticated_responses_are_not_stored(self):
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Admin'
        response = self.client.get('/dashboard')
        self.assertIn('no-store', response.headers.get('Cache-Control', ''))

    def test_no_hardcoded_fallback_secret_key(self):
        self.assertNotIn('7b4e8d2c9a1f5e6a3d8b0c2e9f1a7d6e8b0a2f4c', str(application.app.secret_key))
        self.assertGreaterEqual(len(str(application.app.secret_key)), 32)


class CrossSiteRequestTests(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()

    def test_foreign_origin_post_is_blocked(self):
        response = self.client.post(
            '/login',
            data={'Email': 'someone@example.com', 'Password': 'Password123'},
            headers={'Origin': 'https://evil.example'},
        )
        self.assertEqual(response.status_code, 403)

    def test_foreign_referer_post_is_blocked(self):
        response = self.client.post(
            '/register',
            data={'User_Name': 'x', 'Email': 'x@example.com', 'Password': 'Password123', 'Role': 'Normal User'},
            headers={'Referer': 'https://evil.example/form'},
        )
        self.assertEqual(response.status_code, 403)

    def test_same_origin_post_is_allowed(self):
        response = self.client.post(
            '/login',
            data={'Email': '', 'Password': ''},
            headers={'Origin': 'http://localhost'},
        )
        self.assertNotEqual(response.status_code, 403)

    def test_requests_without_origin_are_allowed(self):
        response = self.client.post('/login', data={'Email': '', 'Password': ''})
        self.assertNotEqual(response.status_code, 403)


class ApiInputTests(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()

    def test_malformed_json_body_returns_400(self):
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Normal User'
        response = self.client.post('/api/predict', data='not json', content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_empty_json_body_returns_400(self):
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['role'] = 'Normal User'
        response = self.client.post('/api/predict', json={})
        self.assertEqual(response.status_code, 400)

    def test_unauthenticated_api_call_returns_401(self):
        response = self.client.post('/api/predict', json={})
        self.assertEqual(response.status_code, 401)


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        with application._RATE_LOCK:
            application._RATE_BUCKETS.clear()
        self.client = application.app.test_client()

    def tearDown(self):
        with application._RATE_LOCK:
            application._RATE_BUCKETS.clear()

    def test_repeated_failed_sign_ins_are_throttled(self):
        payload = {'Email': 'nobody@example.com', 'Password': 'WrongPassword1'}
        for _ in range(10):
            self.client.post('/login', data=payload)
        response = self.client.post('/login', data=payload, follow_redirects=True)
        self.assertIn(b'Too many sign-in attempts', response.data)


class PasswordPolicyTests(unittest.TestCase):
    def test_short_password_rejected(self):
        self.assertIsNotNone(application.validate_password('Abc123'))

    def test_letters_only_rejected(self):
        self.assertIsNotNone(application.validate_password('onlyletters'))

    def test_digits_only_rejected(self):
        self.assertIsNotNone(application.validate_password('1234567890'))

    def test_strong_password_accepted(self):
        self.assertIsNone(application.validate_password('Monsoon2026'))

    def test_email_pattern(self):
        self.assertTrue(application.EMAIL_RE.match('ops@flood.gov.in'))
        self.assertFalse(application.EMAIL_RE.match('not-an-email'))

    def test_registration_rejects_weak_password(self):
        client = application.app.test_client()
        response = client.post('/register', data={
            'User_Name': 'Weak User',
            'Email': 'weak-user@example.com',
            'Password': 'abc',
            'Role': 'Normal User',
        }, follow_redirects=True)
        self.assertIn(b'at least 8 characters', response.data)


class HelperTests(unittest.TestCase):
    def test_boolean_parsing(self):
        self.assertFalse(application.as_bool('false'))
        self.assertFalse(application.as_bool('0'))
        self.assertTrue(application.as_bool('true'))
        self.assertTrue(application.as_bool(True))
        self.assertTrue(application.as_bool(None, default=True))

    def test_corrupt_password_hash_does_not_raise(self):
        self.assertFalse(application.verify_password('not-a-valid-hash', 'password'))

    def test_project_paths_are_absolute(self):
        import os
        self.assertTrue(os.path.isabs(application.MODEL_PATH))
        self.assertTrue(os.path.isabs(application.DATABASE_PATH))


class DeploymentToggleTests(unittest.TestCase):
    def test_rate_limiter_can_be_disabled_for_load_tests(self):
        original = application.RATE_LIMIT_DISABLED
        application.RATE_LIMIT_DISABLED = True
        try:
            for _ in range(50):
                self.assertEqual(application.rate_limit_exceeded('unit-test', 1, 60), 0)
        finally:
            application.RATE_LIMIT_DISABLED = original
            with application._RATE_LOCK:
                application._RATE_BUCKETS.clear()

    def test_hsts_header_only_when_enabled(self):
        original = application.HSTS_ENABLED
        client = application.app.test_client()
        try:
            application.HSTS_ENABLED = False
            self.assertIsNone(client.get('/').headers.get('Strict-Transport-Security'))
            application.HSTS_ENABLED = True
            self.assertIn('max-age=', client.get('/').headers.get('Strict-Transport-Security', ''))
        finally:
            application.HSTS_ENABLED = original

    def test_proxy_fix_is_optional(self):
        self.assertFalse(application.TRUST_PROXY)
        self.assertIsNotNone(application.app.wsgi_app)


if __name__ == '__main__':
    unittest.main()
