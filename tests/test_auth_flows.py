"""Email verification and password reset flows, run against a temporary database."""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app as application
import db as database

USERS_DDL = '''
CREATE TABLE users (
    User_ID INTEGER PRIMARY KEY AUTOINCREMENT,
    User_Name TEXT NOT NULL,
    Email TEXT UNIQUE NOT NULL,
    Password TEXT NOT NULL,
    Role TEXT NOT NULL,
    Phone_Number TEXT,
    Organization TEXT,
    Created_At DATETIME DEFAULT CURRENT_TIMESTAMP,
    Updated_At DATETIME DEFAULT CURRENT_TIMESTAMP
);
'''

REGISTRATION = {
    'User_Name': 'Duty Officer',
    'Email': 'officer@example.com',
    'Password': 'Monsoon2026',
    'Role': 'Meteorologist',
    'Organization': 'State Flood Cell',
}


class TempDatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = os.path.join(self.tmp.name, 'auth.db')
        connection = sqlite3.connect(self.db_path)
        connection.executescript(USERS_DDL)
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

    def query(self, sql, params=()):
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(sql, params).fetchall()
        finally:
            connection.close()

    def register(self):
        with patch.object(application, 'send_verification_email') as sender:
            self.client.post('/register', data=REGISTRATION)
        self.assertTrue(sender.called, 'registration should send a confirmation link')
        return sender.call_args[0][2]


class VerificationTests(TempDatabaseTestCase):
    def test_registration_sends_a_token_and_verification_confirms_it(self):
        token = self.register()
        rows = self.query('SELECT Email_Verified FROM users WHERE Email = ?',
                          (REGISTRATION['Email'],))
        self.assertEqual(rows[0]['Email_Verified'], 0)
        self.assertEqual(len(self.query('SELECT * FROM auth_tokens')), 1)

        response = self.client.get(f'/verify-email/{token}')
        self.assertEqual(response.status_code, 302)
        rows = self.query('SELECT Email_Verified FROM users WHERE Email = ?',
                          (REGISTRATION['Email'],))
        self.assertEqual(rows[0]['Email_Verified'], 1)

    def test_a_confirmation_link_works_only_once(self):
        token = self.register()
        self.client.get(f'/verify-email/{token}')
        self.client.get(f'/verify-email/{token}')
        used = self.query('SELECT Used_At FROM auth_tokens')
        self.assertTrue(used[0]['Used_At'])

    def test_unknown_confirmation_token_is_rejected(self):
        self.register()
        response = self.client.get('/verify-email/not-a-real-token', follow_redirects=True)
        self.assertIn(b'invalid or has expired', response.data)

    def test_login_blocks_unverified_account_when_required(self):
        self.register()
        original = application.REQUIRE_VERIFIED_EMAIL
        application.REQUIRE_VERIFIED_EMAIL = True
        try:
            response = self.client.post('/login', data={
                'Email': REGISTRATION['Email'], 'Password': REGISTRATION['Password']},
                follow_redirects=True)
            self.assertIn(b'Confirm your email address', response.data)
        finally:
            application.REQUIRE_VERIFIED_EMAIL = original


class PasswordResetTests(TempDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self._verify()

    def _verify(self):
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute('UPDATE users SET Email_Verified = 1')
            connection.commit()
        finally:
            connection.close()

    def request_reset(self):
        with patch.object(application, 'send_password_reset_email') as sender:
            response = self.client.post('/forgot-password',
                                        data={'Email': REGISTRATION['Email']},
                                        follow_redirects=True)
        self.assertTrue(sender.called)
        return sender.call_args[0][2], response

    def test_forgot_password_does_not_reveal_accounts(self):
        with patch.object(application, 'send_password_reset_email') as sender:
            known = self.client.post('/forgot-password',
                                     data={'Email': REGISTRATION['Email']},
                                     follow_redirects=True)
            unknown = self.client.post('/forgot-password',
                                       data={'Email': 'nobody@example.com'},
                                        follow_redirects=True)
        self.assertIn(b'If that address has an account', known.data)
        self.assertIn(b'If that address has an account', unknown.data)
        self.assertEqual(sender.call_count, 1)

    def test_reset_changes_the_password_and_the_token_is_single_use(self):
        token, _ = self.request_reset()
        response = self.client.post(f'/reset-password/{token}', data={
            'Password': 'NewMonsoon2027', 'Confirm_Password': 'NewMonsoon2027'},
            follow_redirects=True)
        self.assertIn(b'Password updated', response.data)

        login = self.client.post('/login', data={
            'Email': REGISTRATION['Email'], 'Password': 'NewMonsoon2027'})
        self.assertEqual(login.status_code, 302)
        self.assertIn('/dashboard', login.headers.get('Location', ''))

        again = self.client.post(f'/reset-password/{token}', data={
            'Password': 'Another2028', 'Confirm_Password': 'Another2028'},
            follow_redirects=True)
        self.assertIn(b'invalid or has expired', again.data)

    def test_weak_or_mismatched_passwords_are_rejected(self):
        token, _ = self.request_reset()
        weak = self.client.post(f'/reset-password/{token}', data={
            'Password': 'short', 'Confirm_Password': 'short'}, follow_redirects=True)
        self.assertIn(b'at least 8 characters', weak.data)

        mismatch = self.client.post(f'/reset-password/{token}', data={
            'Password': 'Monsoon2027', 'Confirm_Password': 'Monsoon2028'},
            follow_redirects=True)
        self.assertIn(b'do not match', mismatch.data)

    def test_expired_tokens_are_rejected(self):
        token, _ = self.request_reset()
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute("UPDATE auth_tokens SET Expires_At = '2000-01-01 00:00:00'")
            connection.commit()
        finally:
            connection.close()
        response = self.client.post(f'/reset-password/{token}', data={
            'Password': 'Monsoon2027', 'Confirm_Password': 'Monsoon2027'},
            follow_redirects=True)
        self.assertIn(b'invalid or has expired', response.data)


if __name__ == '__main__':
    unittest.main()
