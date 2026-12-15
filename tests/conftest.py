"""Shared test fixtures.

``seeded_database`` exists because several tests sign a user in by writing
``session['user_id'] = 1`` directly. That id used to come from
``data/flood_prediction.db``, a SQLite file committed to the repository: a database file should
never be shipped (it carried password hashes) and its row ids are not stable across databases.
The fixture gives such tests a hermetic database that actually contains user 1, so the assertion
they make -- "an authenticated request behaves like one" -- stays exactly as written.
"""
import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db as database  # noqa: E402  (path set up above)
import db_setup  # noqa: E402


def _insert_user(connection, user_id, email, role):
    """Insert the user only when the row is missing, so fixtures may run in any order."""
    existing = connection.execute(
        'SELECT User_ID FROM users WHERE User_ID = ?', (user_id,)).fetchone()
    if existing is not None:
        return
    connection.execute(
        'INSERT INTO users (User_ID, User_Name, Email, Password, Role, Email_Verified)'
        ' VALUES (?, ?, ?, ?, ?, 1)',
        (user_id, f'Test {role}', email, 'x', role))


@pytest.fixture
def seeded_database():
    """A temporary SQLite database with an Admin (id 1) and a Normal User (id 2)."""
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    path = os.path.join(tmp.name, 'seeded.db')
    connection = sqlite3.connect(path)
    db_setup.create_schema(connection)
    _insert_user(connection, 1, 'admin.tests@example.com', 'Admin')
    _insert_user(connection, 2, 'user.tests@example.com', 'Normal User')
    connection.commit()
    connection.close()

    original_path, original_pg = database.DATABASE_PATH, database.IS_POSTGRES
    database.DATABASE_PATH, database.IS_POSTGRES = path, False
    database.ensure_schema()
    _clear_rate_limits()
    try:
        yield path
    finally:
        database.DATABASE_PATH, database.IS_POSTGRES = original_path, original_pg
        _clear_rate_limits()
        tmp.cleanup()


def _clear_rate_limits():
    try:
        import app as application
    except Exception:
        return
    lock = getattr(application, '_RATE_LOCK', None)
    buckets = getattr(application, '_RATE_BUCKETS', None)
    if lock is not None and buckets is not None:
        with lock:
            buckets.clear()
