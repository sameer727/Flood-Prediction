"""Copying the legacy SQLite data into the configured database."""
import os
import sqlite3
import tempfile

import pytest

import migrate_legacy_data as migration


def _legacy_database():
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'legacy.db')
    conn = sqlite3.connect(path)
    conn.executescript('''
        CREATE TABLE users (User_ID INTEGER PRIMARY KEY AUTOINCREMENT, User_Name TEXT,
            Email TEXT UNIQUE, Password TEXT, Role TEXT, Phone_Number TEXT, Organization TEXT,
            Created_At DATETIME, Updated_At DATETIME, Email_Verified INTEGER DEFAULT 0);
        CREATE TABLE weather_data (Weather_Data_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Annual_Rainfall REAL, Seasonal_Rainfall REAL, Cloud_Cover REAL,
            Humidity REAL, Temperature REAL, River_Water_Level REAL, Drainage_Capacity REAL,
            Water_Flow REAL, Reservoir_Level REAL, Soil_Moisture REAL, Date TEXT, Time TEXT,
            Location TEXT, Prediction_Status TEXT);
        CREATE TABLE predictions (Prediction_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Weather_Data_ID INTEGER, Prediction INTEGER, Probability REAL,
            Confidence TEXT, Prediction_Date DATETIME);
        CREATE TABLE alert_subscriptions (Alert_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, State TEXT, Min_Band TEXT, Last_Sent_On TEXT, Created_At DATETIME);
        INSERT INTO users (User_ID, User_Name, Email, Password, Role, Email_Verified)
            VALUES (1, 'Admin', 'admin@flood.com', 'scrypt:hash', 'Admin', 1);
        INSERT INTO weather_data (Weather_Data_ID, User_ID, Annual_Rainfall, Seasonal_Rainfall,
            Cloud_Cover, Humidity, Temperature, River_Water_Level, Drainage_Capacity, Water_Flow,
            Reservoir_Level, Soil_Moisture, Date, Time, Location, Prediction_Status)
            VALUES (1, 1, 100, 80, 40, 70, 28, 5, 60, 900, 30, 45, '2026-01-01', '10:00', 'Assam', 'Done');
        INSERT INTO predictions (Prediction_ID, User_ID, Weather_Data_ID, Prediction, Probability,
            Confidence, Prediction_Date) VALUES (1, 1, 1, 1, 61.5, 'Medium', '2026-01-01 10:00:00');
    ''')
    conn.commit()
    conn.close()
    return path


def test_dry_run_writes_nothing():
    legacy = _legacy_database()
    target = os.path.join(tempfile.mkdtemp(), 'new.db')
    lines = []
    migration.migrate(legacy, target, apply=False, out=lines.append)
    assert not os.path.exists(target), 'a dry run must not create the target'
    assert any('would be inserted' in line for line in lines)


def test_apply_copies_rows_and_is_idempotent():
    legacy = _legacy_database()
    target = os.path.join(tempfile.mkdtemp(), 'new.db')

    migration.migrate(legacy, target, apply=True, out=lambda *_: None)
    conn = sqlite3.connect(target)
    assert conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 1
    assert conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0] == 1
    admin = conn.execute("SELECT Email, Password, Role FROM users").fetchone()
    assert admin == ('admin@flood.com', 'scrypt:hash', 'Admin')
    assert conn.execute('SELECT Probability FROM predictions').fetchone()[0] == 61.5
    conn.close()

    totals = migration.migrate(legacy, target, apply=True, out=lambda *_: None)
    assert totals['inserted'] == 0, 'a second run must not duplicate anything'
    assert totals['present'] == 3, (
        'a second run must recognise every row as present - a scalar/tuple shape mismatch '
        'between existing_keys() and the membership check made all of them look new')
    conn = sqlite3.connect(target)
    assert conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0] == 1
    conn.close()


def test_requires_a_target():
    with pytest.raises(SystemExit):
        migration.main(['--sqlite', _legacy_database(), '--database-url', ''])


class _StubCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _StubPostgres:
    """Minimal stand-in for a psycopg connection serving lower-case catalog names."""

    def __init__(self, columns):
        self._columns = columns

    def execute(self, sql, params=None):
        if 'information_schema.columns' in sql:
            return _StubCursor([(c,) for c in self._columns])
        raise AssertionError('unexpected query: ' + sql)


def test_column_matching_ignores_postgres_case_folding():
    """information_schema reports user_id; the legacy SQLite schema says User_ID.

    This exact mismatch made the first production run report every column as missing and
    abort with "ValueError: 'Email' is not in list", even though ensure_schema had created
    all the tables.
    """
    stub = _StubPostgres(['user_id', 'user_name', 'email', 'password', 'role'])
    available = migration.target_columns(stub, True, 'users')
    source = ['User_ID', 'User_Name', 'Email', 'Password', 'Role', 'Phone_Number']
    usable = [c for c in source if c.lower() in available]
    missing = [c for c in source if c.lower() not in available]
    assert usable == source[:5]
    assert missing == ['Phone_Number']


def _database_with_qa_accounts():
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'with_qa.db')
    conn = sqlite3.connect(path)
    conn.executescript('''
        CREATE TABLE users (User_ID INTEGER PRIMARY KEY AUTOINCREMENT, User_Name TEXT,
            Email TEXT UNIQUE, Password TEXT, Role TEXT, Phone_Number TEXT, Organization TEXT,
            Created_At DATETIME, Updated_At DATETIME, Email_Verified INTEGER DEFAULT 0);
        CREATE TABLE weather_data (Weather_Data_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Annual_Rainfall REAL, Seasonal_Rainfall REAL, Cloud_Cover REAL,
            Humidity REAL, Temperature REAL, River_Water_Level REAL, Drainage_Capacity REAL,
            Water_Flow REAL, Reservoir_Level REAL, Soil_Moisture REAL, Date TEXT, Time TEXT,
            Location TEXT, Prediction_Status TEXT);
        CREATE TABLE predictions (Prediction_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Weather_Data_ID INTEGER, Prediction INTEGER, Probability REAL,
            Confidence TEXT, Prediction_Date DATETIME);
        CREATE TABLE alert_subscriptions (Alert_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, State TEXT, Min_Band TEXT, Last_Sent_On TEXT, Created_At DATETIME);
        CREATE TABLE auth_tokens (Token_ID INTEGER PRIMARY KEY AUTOINCREMENT, User_ID INTEGER,
            Token_Hash TEXT, Purpose TEXT, Expires_At DATETIME, Used_At DATETIME,
            Created_At DATETIME);
        INSERT INTO users (User_ID, Email, Role) VALUES (1, 'qa.e2e@example.com', 'Normal User');
        INSERT INTO users (User_ID, Email, Role) VALUES (2, 'real@example.com', 'Admin');
        INSERT INTO weather_data (Weather_Data_ID, User_ID, Date, Time, Location,
            Prediction_Status) VALUES (1, 1, '2026-01-01', '10:00', 'Assam', 'Done');
        INSERT INTO predictions (Prediction_ID, User_ID, Weather_Data_ID, Prediction, Probability,
            Confidence, Prediction_Date) VALUES (1, 1, 1, 1, 50.0, 'Medium', '2026-01-01 10:00:00');
        INSERT INTO auth_tokens (Token_ID, User_ID, Token_Hash, Purpose) VALUES (1, 1, 'h', 'email');
    ''')
    conn.commit()
    conn.close()
    return path


def test_purge_removes_only_the_test_accounts():
    path = _database_with_qa_accounts()
    conn = sqlite3.connect(path)
    counts = migration.purge_test_accounts(conn, False, out=lambda *_: None)
    assert counts['users'] == 1 and counts['predictions'] == 1
    assert counts['weather_data'] == 1 and counts['auth_tokens'] == 1
    remaining = conn.execute('SELECT Email FROM users').fetchall()
    assert remaining == [('real@example.com',)]
    assert conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0] == 0
    conn.close()


def test_ids_are_shifted_to_avoid_collisions():
    legacy = _legacy_database()
    target = os.path.join(tempfile.mkdtemp(), 'occupied.db')
    conn = sqlite3.connect(target)
    conn.executescript("""
        CREATE TABLE users (User_ID INTEGER PRIMARY KEY AUTOINCREMENT, User_Name TEXT,
            Email TEXT UNIQUE, Password TEXT, Role TEXT, Phone_Number TEXT, Organization TEXT,
            Created_At DATETIME, Updated_At DATETIME, Email_Verified INTEGER DEFAULT 0);
        CREATE TABLE weather_data (Weather_Data_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Annual_Rainfall REAL, Seasonal_Rainfall REAL, Cloud_Cover REAL,
            Humidity REAL, Temperature REAL, River_Water_Level REAL, Drainage_Capacity REAL,
            Water_Flow REAL, Reservoir_Level REAL, Soil_Moisture REAL, Date TEXT, Time TEXT,
            Location TEXT, Prediction_Status TEXT);
        CREATE TABLE predictions (Prediction_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Weather_Data_ID INTEGER, Prediction INTEGER, Probability REAL,
            Confidence TEXT, Prediction_Date DATETIME);
        CREATE TABLE alert_subscriptions (Alert_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, State TEXT, Min_Band TEXT, Last_Sent_On TEXT, Created_At DATETIME);
        INSERT INTO users (User_ID, Email, Role) VALUES (1, 'someone.else@example.com', 'Normal User');
        INSERT INTO weather_data (Weather_Data_ID, User_ID, Date, Time, Location,
            Prediction_Status) VALUES (1, 1, '2026-02-02', '11:00', 'Bihar', 'Done');
        INSERT INTO predictions (Prediction_ID, User_ID, Weather_Data_ID, Prediction, Probability,
            Confidence, Prediction_Date) VALUES (1, 1, 1, 0, 10.0, 'Low', '2026-02-02 11:00:00');
    """)
    conn.commit()

    migration.migrate(legacy, target, apply=True, out=lambda *_: None, connection=conn,
                      is_postgres=False)
    assert conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 2
    # the pre-existing rows are untouched
    assert conn.execute('SELECT Email FROM users WHERE User_ID = 1').fetchone()[0]         == 'someone.else@example.com'
    assert conn.execute('SELECT Probability FROM predictions WHERE Prediction_ID = 1')         .fetchone()[0] == 10.0
    # the legacy rows landed at id + ID_OFFSET with consistent foreign keys
    assert conn.execute('SELECT User_ID FROM users WHERE Email = ?',         ('admin@flood.com',)).fetchone()[0] == 1 + migration.ID_OFFSET
    row = conn.execute('SELECT User_ID, Weather_Data_ID FROM predictions'
                       ' WHERE Prediction_ID = ?', (1 + migration.ID_OFFSET,)).fetchone()
    assert row == (1 + migration.ID_OFFSET, 1 + migration.ID_OFFSET), row
    conn.close()


def test_existing_email_reattaches_children_to_the_surviving_account():
    legacy = _legacy_database()
    target = os.path.join(tempfile.mkdtemp(), 'reattach.db')
    conn = sqlite3.connect(target)
    conn.executescript("""
        CREATE TABLE users (User_ID INTEGER PRIMARY KEY AUTOINCREMENT, User_Name TEXT,
            Email TEXT UNIQUE, Password TEXT, Role TEXT, Phone_Number TEXT, Organization TEXT,
            Created_At DATETIME, Updated_At DATETIME, Email_Verified INTEGER DEFAULT 0);
        CREATE TABLE weather_data (Weather_Data_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Annual_Rainfall REAL, Seasonal_Rainfall REAL, Cloud_Cover REAL,
            Humidity REAL, Temperature REAL, River_Water_Level REAL, Drainage_Capacity REAL,
            Water_Flow REAL, Reservoir_Level REAL, Soil_Moisture REAL, Date TEXT, Time TEXT,
            Location TEXT, Prediction_Status TEXT);
        CREATE TABLE predictions (Prediction_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, Weather_Data_ID INTEGER, Prediction INTEGER, Probability REAL,
            Confidence TEXT, Prediction_Date DATETIME);
        CREATE TABLE alert_subscriptions (Alert_ID INTEGER PRIMARY KEY AUTOINCREMENT,
            User_ID INTEGER, State TEXT, Min_Band TEXT, Last_Sent_On TEXT, Created_At DATETIME);
        INSERT INTO users (User_ID, Email, Role) VALUES (5, 'admin@flood.com', 'Admin');
    """)
    conn.commit()

    migration.migrate(legacy, target, apply=True, out=lambda *_: None, connection=conn,
                      is_postgres=False)
    # the account was not duplicated and the legacy rows point at its real id
    assert conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 1
    row = conn.execute('SELECT User_ID, Weather_Data_ID FROM predictions').fetchone()
    assert row == (5, 1 + migration.ID_OFFSET), row
    weather_user = conn.execute('SELECT User_ID FROM weather_data').fetchone()[0]
    assert weather_user == 5
    conn.close()
