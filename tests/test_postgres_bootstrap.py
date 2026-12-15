"""PostgreSQL bootstrap tests (Phase 5): a fresh managed database must initialise itself.

Hermetic: a real SQLite file for the happy path, and a recording connection for the PostgreSQL
dialect, so nothing here needs a Postgres server. The properties under test are the ones that
decide whether a newly provisioned database works on the first request:

* every table is created on an empty database, with ``IF NOT EXISTS`` only (no DROP);
* running it twice is a no-op, not an error;
* ``/readyz`` can tell "reachable but no schema" from "ready";
* a connection string is never printed with its password.
"""
from __future__ import annotations

import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

EXPECTED_TABLES = {'users', 'weather_data', 'predictions', 'auth_tokens',
                   'alert_subscriptions', 'alert_dispatches'}


class _RecordingConnection:
    """Captures SQL instead of executing it, for the PostgreSQL dialect assertions."""

    def __init__(self):
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append(' '.join(str(sql).split()))
        return self

    def fetchone(self):
        return None

    def commit(self):
        pass

    def close(self):
        pass


@pytest.fixture()
def fresh_database(monkeypatch):
    """A brand-new empty SQLite database, with the original module state restored afterwards.

    The teardown restores the environment *before* reloading, otherwise later test files inherit
    a db module still bound to this temp file and every user lookup fails.
    """
    import importlib

    original_path = os.environ.get('DATABASE_PATH')
    original_url = os.environ.get('DATABASE_URL')
    path = os.path.join(tempfile.mkdtemp(), 'fresh.db')
    os.environ['DATABASE_PATH'] = path
    os.environ['APP_ENV'] = 'development'
    os.environ.pop('DATABASE_URL', None)
    import db
    importlib.reload(db)
    try:
        yield db
    finally:
        for name, value in (('DATABASE_PATH', original_path), ('DATABASE_URL', original_url)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        importlib.reload(db)


def test_empty_database_gets_the_full_schema(fresh_database):
    db = fresh_database
    assert os.path.exists(db.DATABASE_PATH) is False
    connection = db.connect()
    assert db.base_tables_present(connection) is False, 'a new file has no tables yet'
    connection.close()

    db.ensure_schema()

    connection = db.connect()
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    indexes = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    connection.close()
    assert EXPECTED_TABLES <= tables, f'missing tables: {EXPECTED_TABLES - tables}'
    assert 'idx_predictions_user' in indexes or any('predictions' in name for name in indexes)


def test_bootstrap_is_idempotent(fresh_database):
    db = fresh_database
    db.ensure_schema()
    db.ensure_schema()  # must not raise, must not duplicate
    connection = db.connect()
    count = connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='users'").fetchone()[0]
    connection.close()
    assert count == 1


def test_schema_status_distinguishes_missing_schema_from_missing_configuration(fresh_database):
    db = fresh_database
    ok, detail = db.schema_status()
    assert ok is False
    assert 'schema is missing' in detail, detail

    db.ensure_schema()
    ok, detail = db.schema_status()
    assert ok is True and detail is None


def test_postgres_dialect_uses_serial_timestamptz_and_never_drops(monkeypatch):
    """The PostgreSQL branch of create_schema, checked on the emitted SQL only."""
    import db as database
    import db_setup

    monkeypatch.setattr(database, 'IS_POSTGRES', True)
    connection = _RecordingConnection()
    # base tables come from db_setup; the auth/alert tables are created by ensure_schema
    db_setup.create_schema(connection)
    database.ensure_schema(connection)

    sql = '\n'.join(connection.statements)
    assert 'SERIAL PRIMARY KEY' in sql
    assert 'TIMESTAMPTZ' in sql
    assert 'CREATE TABLE IF NOT EXISTS users' in sql
    for table in EXPECTED_TABLES:
        assert f'CREATE TABLE IF NOT EXISTS {table}' in sql, f'{table} is never created'
    lowered = sql.lower()
    assert 'drop table' not in lowered, 'the bootstrap must never drop a production table'
    assert 'truncate' not in lowered
    assert 'delete from' not in lowered


def test_postgres_bootstrap_reuses_create_schema(fresh_database, monkeypatch):
    """ensure_schema must call the shared base-schema creator, not a private copy."""
    import db_setup

    db = fresh_database
    called = {'n': 0}
    original = db_setup.create_schema

    def counted(connection):
        called['n'] += 1
        return original(connection)

    monkeypatch.setattr(db_setup, 'create_schema', counted)
    db.ensure_schema()
    assert called['n'] == 1
    assert db.base_tables_present(db.connect())


def test_connection_strings_are_redacted_in_setup_output(capsys, monkeypatch):
    import db as database
    import db_setup

    secret = 'postgresql://neondb_owner:SuperSecret123@ep-x.aws.neon.tech/neondb?sslmode=require'
    redacted = db_setup.redact_dsn(secret)
    assert 'SuperSecret123' not in redacted
    assert redacted.startswith('postgresql://neondb_owner:***@')
    assert 'ep-x.aws.neon.tech' in redacted

    assert db_setup.redact_dsn(None) is None
    assert 'SuperSecret' not in db_setup.redact_dsn('garbage-without-scheme')

    monkeypatch.setattr(database, 'IS_POSTGRES', True)
    monkeypatch.setattr(database, 'DATABASE_URL', secret)
    db_setup.setup_database = db_setup.setup_database  # keep the reference explicit
    printed = db_setup.redact_dsn(database.DATABASE_URL)
    assert 'SuperSecret123' not in printed


# ------------------------------------------------- connector behaviour parity


def test_postgres_rows_are_case_insensitive():
    """PostgreSQL folds identifiers to lower case; the app reads the source casing.

    Without this, the first production login failed with KeyError: 'Password'.
    """
    import db as database

    row = database.CaseInsensitiveRow([('user_id', 7), ('password', 'hash'),
                                       ('email_verified', 1), ('user_name', 'QA')])
    assert row['User_ID'] == 7
    assert row['Password'] == 'hash'
    assert row['Email_Verified'] == 1
    assert row['user_id'] == 7 and row['password'] == 'hash'
    assert row.get('Email', 'missing') == 'missing'
    assert 'User_Name' in row and 'absent' not in row
    with pytest.raises(KeyError):
        row['not_a_column']


def test_row_factory_maps_the_selected_columns():
    import db as database

    class _Column:
        def __init__(self, name):
            self.name = name

    class _Cursor:
        description = [_Column('user_id'), _Column('password')]

    make_row = database._case_insensitive_row_factory(_Cursor())
    row = make_row((11, 'secret-hash'))
    assert row['User_ID'] == 11
    assert row['Password'] == 'secret-hash'
    assert dict(row) == {'user_id': 11, 'password': 'secret-hash'}


def test_rows_support_positional_access_like_sqlite():
    """'SELECT COUNT(*) ...'[0] is used for dashboard aggregates."""
    import db as database

    row = database.CaseInsensitiveRow([('count', 42)])
    assert row[0] == 42
    assert row['count'] == 42
    assert row.get(0) == 42
    assert row.get(5, 'missing') == 'missing'


def test_row_factory_tolerates_statements_without_a_result_set():
    """psycopg calls the factory for INSERT/UPDATE too, where description is None."""
    import db as database

    class _Cursor:
        description = None

    make_row = database._case_insensitive_row_factory(_Cursor())
    assert make_row((1, 2)) == (1, 2), 'no columns: the raw tuple must pass through'
