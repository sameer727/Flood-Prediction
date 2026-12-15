"""Copying the legacy SQLite data into the configured database."""
import os
import sqlite3
import tempfile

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
    conn = sqlite3.connect(target)
    assert conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0] == 1
    conn.close()


def test_requires_a_target():
    import pytest
    with pytest.raises(SystemExit):
        migration.main(['--sqlite', _legacy_database(), '--database-url', ''])
